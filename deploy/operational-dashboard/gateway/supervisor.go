// The gateway supervisor prepares the credential and keeps nginx and its
// error sanitizer in the same failure domain. It has no network listener.
package main

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/signal"
	"regexp"
	"strings"
	"syscall"
	"time"
)

const (
	credentialEnv  = "AOTS_DASHBOARD_HTPASSWD"
	credentialFile = "/run/aots-gateway/htpasswd"
)

var (
	// One bcrypt record; cap the work factor, and require canonical base64
	// terminal characters in the salt and checksum. No comments or extra users.
	recordFormat = regexp.MustCompile(`^[A-Za-z0-9._@-]{1,64}:\$2[by]\$1[012]\$[./A-Za-z0-9]{21}[.Oeu][./A-Za-z0-9]{30}[.CGKOSWaeimquy26]$`)
	nativePrefix = regexp.MustCompile(`^(?:nginx: \[|[0-9/]{10} [0-9:]{8} \[)(emerg|alert|crit|error|warn|notice|info|debug)\] (?:[0-9]+#[0-9]+: (?:\*[0-9]+ )?)?`)
)

func prepareCredential() string {
	if err := os.Remove(credentialFile); err != nil && !os.IsNotExist(err) {
		return "credential_file_failed"
	}
	record := strings.TrimSuffix(os.Getenv(credentialEnv), "\n")
	os.Unsetenv(credentialEnv)
	if record == "" {
		return "credential_missing"
	}
	if !recordFormat.MatchString(record) {
		return "credential_invalid"
	}
	file, err := os.OpenFile(credentialFile, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	if err != nil {
		return "credential_file_failed"
	}
	_, writeErr := io.WriteString(file, record+"\n")
	closeErr := file.Close()
	if writeErr != nil || closeErr != nil {
		os.Remove(credentialFile)
		return "credential_file_failed"
	}
	return ""
}

func lifecycle(event string) {
	fmt.Fprintf(os.Stderr, "{\"component\":\"gateway\",\"source\":\"supervisor\",\"event\":%q}\n", event)
}

// The only outputs are constants and a level selected from the nativePrefix
// allowlist. Never emit matches from the message, identifiers, or line tails.
func classify(line []byte) (string, string) {
	prefix := nativePrefix.FindSubmatchIndex(line)
	if prefix == nil {
		return "unknown", "native_error"
	}
	level := string(line[prefix[2]:prefix[3]])
	message := string(line[prefix[1]:])
	switch {
	case strings.HasPrefix(message, `user "`):
		return level, "auth_rejected"
	case strings.HasPrefix(message, `open() "/run/aots-gateway/htpasswd" failed`):
		return level, "credential_unavailable"
	case strings.HasPrefix(message, "upstream timed out"):
		return level, "upstream_timeout"
	case strings.HasPrefix(message, "connect() failed"),
		strings.HasPrefix(message, "upstream prematurely closed"),
		strings.HasPrefix(message, "upstream sent"):
		return level, "upstream_failure"
	case level == "emerg":
		return level, "nginx_emergency"
	default:
		return level, "native_error"
	}
}

func relay(input io.Reader, output io.Writer) error {
	// nginx normally caps lines at 2048 bytes. If input is unexpectedly larger,
	// consume it to the next newline without growing memory or echoing fragments.
	reader := bufio.NewReaderSize(input, 4096)
	oversize := false
	for {
		line, err := reader.ReadSlice('\n')
		if err == bufio.ErrBufferFull {
			oversize = true
			continue
		}
		if len(line) > 0 || oversize {
			level, event := "unknown", "native_error"
			if !oversize {
				level, event = classify(line)
			}
			if _, writeErr := fmt.Fprintf(output,
				"{\"component\":\"gateway\",\"source\":\"nginx\",\"level\":%q,\"event\":%q}\n",
				level, event); writeErr != nil {
				return writeErr
			}
			oversize = false
		}
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return err
		}
	}
}

func run() int {
	if event := prepareCredential(); event != "" {
		lifecycle(event)
		return 1
	}
	defer os.Remove(credentialFile)

	startSignals := make(chan os.Signal, 1)
	signal.Notify(startSignals, syscall.SIGTERM, syscall.SIGQUIT, syscall.SIGINT)
	defer signal.Stop(startSignals)
	// Treat a broken diagnostic sink as a write error so the supervisor can
	// kill the whole nginx process group instead of dying on stderr SIGPIPE.
	signal.Ignore(syscall.SIGPIPE)

	native, writer, err := os.Pipe()
	if err != nil {
		lifecycle("log_pipe_failed")
		return 1
	}
	defer native.Close()

	nginx := exec.Command("/usr/sbin/nginx", "-e", "stderr", "-c", "/etc/aots-gateway/nginx.conf", "-g", "daemon off;")
	nginx.Stdout, nginx.Stderr = os.Stdout, writer
	nginx.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	err = nginx.Start()
	writer.Close()
	if err != nil {
		lifecycle("nginx_start_failed")
		return 1
	}

	serverDone := make(chan error, 1)
	relayDone := make(chan error, 1)
	go func() { serverDone <- nginx.Wait() }()
	go func() { relayDone <- relay(native, os.Stderr) }()
	killGroup := func() { syscall.Kill(-nginx.Process.Pid, syscall.SIGKILL) }
	var deadline <-chan time.Time
	var serverErr, relayErr error
	stopping := false
	for serverDone != nil || relayDone != nil {
		select {
		case <-startSignals:
			stopping = true
			startSignals = nil
			if serverDone != nil {
				nginx.Process.Signal(syscall.SIGQUIT)
			}
			deadline = time.After(6 * time.Second)
		case serverErr = <-serverDone:
			serverDone = nil
			killGroup() // no orphan workers after an unexpected master exit
			if relayDone != nil && deadline == nil {
				deadline = time.After(time.Second)
			}
		case relayErr = <-relayDone:
			relayDone = nil
			if serverDone != nil && (relayErr != nil || !stopping) {
				killGroup() // never serve without an error sanitizer
			}
		case <-deadline:
			killGroup()
			lifecycle("shutdown_timeout")
			return 1
		}
	}
	if relayErr != nil {
		lifecycle("log_relay_failed")
		return 1
	}
	if !stopping || serverErr != nil {
		lifecycle("nginx_exited")
		return 1
	}
	return 0
}

func main() { os.Exit(run()) }
