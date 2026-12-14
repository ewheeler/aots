function ambiguousURI(r) {
    // Reject a residual escape, path parameter or Windows-style separator
    // instead of allowing the origin to interpret it differently.
    return /[%\\;]/.test(r.uri) ? '1' : '';
}

async function probe(path) {
    try {
        const reply = await ngx.fetch(`http://127.0.0.1:8000${path}`, { method: 'GET' });
        return String(reply.status);
    } catch (_) {
        // The exception can contain protocol or upstream details; never emit it.
        return 'unreachable';
    }
}

async function health(r) {
    // A browser health request supplies no method, query, headers or body to
    // these separate requests. Get the real endpoints, not their HEAD handlers.
    const [tile, dash] = await Promise.all([probe('/health'), probe('/_dash-dependencies')]);
    r.variables.tile_health = tile;
    r.variables.dash_health = dash;
    const ready = tile === '200' && dash === '200';
    r.return(ready ? 200 : 503, ready ? 'OK\n' : 'Unavailable\n');
}

export default { ambiguousURI, health };
