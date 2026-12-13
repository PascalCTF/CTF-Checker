let refreshInterval = null;
let refreshInFlight = false;
let serverLastUpdateTime = null;

function startAutoRefresh() {
    stopAutoRefresh();
    refreshInterval = setInterval(refreshStatus, 30000);
}
function stopAutoRefresh() {
    clearInterval(refreshInterval);
    refreshInterval = null;
}

async function refreshStatus() {
    if (refreshInFlight) return;
    refreshInFlight = true;
    const state = document.getElementById('refresh-state');
    state.textContent = 'Refreshing…';
    try {
        const response = await fetch(appUrl('api/checker_status'), {
            cache: 'no-store', signal: AbortSignal.timeout(10000)
        });
        if (!response.ok) throw new Error('Unable to refresh');
        const data = await response.json();
        if (!Array.isArray(data.checkers)) throw new Error('Invalid status response');
        updateCheckersTable(data.checkers);
        // Both timestamps use the server clock, avoiding browser timezone offsets.
        const elapsed = new Date(data.polled_at) - new Date(data.server_time);
        serverLastUpdateTime = data.server_time && Number.isFinite(elapsed)
            ? Date.now() - Math.max(0, elapsed) : null;
        updateLastUpdateDisplay();
        state.textContent = 'Updated ' + new Date().toLocaleTimeString();
        state.classList.remove('text-danger');
    } catch (error) {
        state.textContent = 'Connection lost. Retry with Refresh.';
        state.classList.add('text-danger');
    } finally {
        refreshInFlight = false;
    }
}

function updateCheckersTable(checkers) {
    document.getElementById('total-count').textContent = checkers.length;
    document.getElementById('active-count').textContent = checkers.filter(c => c.is_active).length;
    const completed = checkers.filter(c => c.status !== 'pending');
    document.getElementById('success-rate').textContent = completed.length
        ? Math.round(completed.filter(c => c.status === 'success').length / completed.length * 100) + '%'
        : 'N/A';
    const table = document.getElementById('checkers-table');
    // The empty landing page has no table yet. Reload once when its first checker arrives.
    if (!table && checkers.length) {
        window.location.reload();
        return;
    }
    const rows = [...document.querySelectorAll('tr[data-checker-id]')];
    rows.filter(row => !checkers.some(c => c.id === Number(row.dataset.checkerId))).forEach(row => row.remove());
    checkers.forEach(checker => {
        let row = rows.find(r => Number(r.dataset.checkerId) === checker.id);
        if (!row) {
            row = createCheckerRow(checker.id);
            table.prepend(row);
        }
        row.dataset.status = checker.status;
        row.dataset.active = String(checker.is_active);
        row.dataset.name = checker.name.toLowerCase();
        row.querySelector('.status-indicator').className = 'status-indicator status-' + checker.status;
        row.querySelector('.status-text').textContent = capitalizeFirst(checker.status);
        row.querySelector('.inactive-label').hidden = checker.is_active;
        row.children[1].querySelector('strong').textContent = checker.name;
        row.children[1].querySelectorAll('i').forEach(icon => icon.remove());
        row.querySelector('.last-run-time').textContent = checker.last_run
            ? formatDateTime(new Date(checker.last_run)) : 'Never';
        const envCell = row.children[2];
        envCell.replaceChildren();
        (checker.env_keys || []).forEach(key => {
            const badge = document.createElement('span');
            badge.className = 'badge bg-secondary me-1';
            badge.textContent = key;
            envCell.appendChild(badge);
        });
        if (!envCell.hasChildNodes()) envCell.textContent = 'No env vars';
        const toggle = row.querySelector('form button');
        toggle.title = checker.is_active ? 'Deactivate' : 'Activate';
        toggle.setAttribute('aria-label', toggle.title + ' checker');
        toggle.classList.toggle('btn-outline-secondary', checker.is_active);
        toggle.classList.toggle('btn-outline-success', !checker.is_active);
        toggle.querySelector('i').className = 'fas fa-' + (checker.is_active ? 'pause' : 'play');
    });
    filterCheckers();
}

function createCheckerRow(id) {
    const row = document.createElement('tr');
    row.dataset.checkerId = id;
    row.innerHTML = `
        <td><span class="status-indicator"></span><span class="status-text"></span>
            <small class="inactive-label text-muted" hidden>(Inactive)</small></td>
        <td><strong></strong></td><td></td><td><span class="last-run-time"></span></td>
        <td><div class="btn-group btn-group-sm">
            <form method="post"><input type="hidden" name="_csrf_token"><button type="submit" class="btn"><i aria-hidden="true"></i></button></form>
            <a class="btn btn-outline-warning" title="Edit" aria-label="Edit checker"><i aria-hidden="true" class="fas fa-edit"></i></a>
            <button type="button" class="btn btn-outline-info" title="View Details" aria-label="View checker output"><i aria-hidden="true" class="fas fa-eye"></i></button>
            <form method="post"><input type="hidden" name="_csrf_token"><button type="submit" class="btn btn-outline-danger" title="Delete" aria-label="Delete checker"><i aria-hidden="true" class="fas fa-trash"></i></button></form>
        </div></td>`;
    const forms = row.querySelectorAll('form');
    forms[0].action = appUrl('toggle_checker/' + id);
    forms[1].action = appUrl('delete_checker/' + id);
    forms.forEach(form => { form.querySelector('input').value = document.querySelector('meta[name="csrf-token"]').content; });
    forms[1].addEventListener('submit', event => {
        if (!window.confirm('Are you sure you want to delete this checker?')) event.preventDefault();
    });
    row.querySelector('a').href = appUrl('checker_details/' + id);
    row.querySelector('button[type="button"]').addEventListener('click', () => showCheckerDetails(id));
    return row;
}

function filterCheckers() {
    const search = document.getElementById('checker-search');
    if (!search) return;
    const query = search.value.trim().toLowerCase();
    const status = document.getElementById('status-filter').value;
    let count = 0;
    document.querySelectorAll('tr[data-checker-id]').forEach(row => {
        row.hidden = !row.dataset.name.includes(query) || !(status === 'all'
            || (status === 'inactive' ? row.dataset.active === 'false' : row.dataset.status === status));
        if (!row.hidden) count++;
    });
    document.getElementById('visible-count').textContent = count + ' shown';
    const empty = document.getElementById('no-matches');
    empty.hidden = count !== 0;
    empty.textContent = document.querySelectorAll('tr[data-checker-id]').length
        ? 'No checkers match these filters.' : 'No checkers yet. Add a checker to start monitoring.';
}

async function showCheckerDetails(checkerId) {
    const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('checkerDetailsModal'));
    const content = document.getElementById('checkerDetailsContent');
    
    content.innerHTML = `
        <div class="text-center py-3">
            <div class="spinner-border" role="status"><span class="visually-hidden">Loading…</span></div>
            <p class="mt-2">Loading details...</p>
        </div>
    `;
    
    modal.show();
    
    try {
        const response = await fetch(appUrl('api/checker_status'), {signal: AbortSignal.timeout(10000)});
        if (!response.ok) throw new Error("Unable to load checker");
        const data = await response.json();
        const checker = data.checkers.find(c => c.id === checkerId);
        
        if (!checker) {
            throw new Error('Checker not found');
        }
        
        content.innerHTML = `
            <div class="row">
                <div class="col-md-6">
                    <h6><i aria-hidden="true" class="fas fa-info-circle me-2"></i>Basic Information</h6>
                    <table class="table table-sm">
                        <tr>
                            <td><strong>Name:</strong></td>
                            <td>${escapeHtml(checker.name)}</td>
                        </tr>
                        <tr>
                            <td><strong>Status:</strong></td>
                            <td>
                                <span class="status-indicator status-${checker.status}"></span>
                                ${capitalizeFirst(checker.status)}
                            </td>
                        </tr>
                        <tr>
                            <td><strong>Active:</strong></td>
                            <td>${checker.is_active ? 'Yes' : 'No'}</td>
                        </tr>
                        <tr>
                            <td><strong>Last Run:</strong></td>
                            <td>${checker.last_run ? formatDateTime(new Date(checker.last_run)) : 'Never'}</td>
                        </tr>
                    </table>
                </div>
                <div class="col-md-6">
                    <h6><i aria-hidden="true" class="fas fa-terminal me-2"></i>Recent Output</h6>
                    <pre class="bg-dark text-light p-2 rounded" style="max-height: 200px; overflow-y: auto; font-size: 0.8rem;">${escapeHtml(checker.recent_output || 'No recent output')}</pre>
                    ${checker.error_message ? `
                        <h6 class="mt-3 text-warning"><i aria-hidden="true" class="fas fa-exclamation-triangle me-2"></i>Error Message</h6>
                        <div class="alert alert-warning">
                            <small>${escapeHtml(checker.error_message)}</small>
                        </div>
                    ` : ''}
                </div>
            </div>
        `;
        
    } catch (error) {
        console.error('Error loading checker details:', error);
        content.innerHTML = `
            <div class="alert alert-danger">
                <i aria-hidden="true" class="fas fa-exclamation-triangle me-2"></i>
                Failed to load checker details: ${escapeHtml(error.message)}
            </div>
        `;
    }
}

function capitalizeFirst(str) {
    return str.charAt(0).toUpperCase() + str.slice(1);
}

function formatDateTime(date) {
    return date.toLocaleString();
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

function updateLastUpdateDisplay() {
    const element = document.getElementById('last-update');
    element.classList.remove('text-warning');
    if (serverLastUpdateTime === null) {
        element.textContent = 'Not reported yet';
        element.title = 'The scheduler has not reported a cycle yet.';
        return;
    }
    const seconds = Math.max(0, Math.floor((Date.now() - serverLastUpdateTime) / 1000));
    element.classList.toggle('text-warning', seconds > 120);
    element.title = seconds > 120 ? 'Scheduler cycle is overdue. Check the scheduler logs.' : 'Last scheduler cycle started';
    element.textContent = seconds < 60 ? seconds + 's ago'
        : seconds < 3600 ? Math.floor(seconds / 60) + 'm ago'
        : Math.floor(seconds / 3600) + 'h ago';
}

document.addEventListener('DOMContentLoaded', () => {
    document.getElementById('checker-search')?.addEventListener('input', filterCheckers);
    document.getElementById('status-filter')?.addEventListener('change', filterCheckers);
    filterCheckers();
    refreshStatus();
    startAutoRefresh();
    setInterval(updateLastUpdateDisplay, 1000);
});
document.addEventListener('visibilitychange', () => {
    stopAutoRefresh();
    if (document.visibilityState === 'visible') {
        refreshStatus();
        startAutoRefresh();
    }
});
