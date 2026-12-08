// UI Components for NAZMan

// Escape HTML entities to prevent XSS
function escapeHtml(text) {
    if (!text) return '';
    const map = {
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#039;'
    };
    return text.toString().replace(/[&<>"']/g, m => map[m]);
}

// Notification journal. Every fly-in toast is mirrored to the server-side
// circular journal so missed messages can be reviewed later from the Messages
// modal in the header. The server is the source of truth; toasts are still
// shown instantly and fall back to toast-only when the journal is unreachable.

// Alert function. Completion toasts for work the server already journals
// (backups, restores) pass { mirror: false } so the journal keeps a single,
// detailed entry instead of a duplicate zero-value "ui" one.
function showAlert(message, type = 'success', duration = 3000, options = {}) {
    const alert = document.createElement('div');
    alert.className = `alert alert-${type}`;
    alert.textContent = message;
    document.body.appendChild(alert);

    setTimeout(() => {
        alert.remove();
    }, duration);

    if (options.mirror === false) return;

    if (typeof api !== 'undefined' && api.postNotification) {
        const level = ['success', 'warning', 'error', 'info'].includes(type) ? type : 'info';
        api.postNotification({ message: String(message), level, source: 'ui' })
            .then(() => refreshNotificationBadge())
            .catch(() => {});
    }
}

function notificationMeta(n) {
    const when = formatDate(n.ts);
    const parts = [];
    if (n.source) parts.push(n.source);
    if (n.duration_ms != null) parts.push(formatDuration(n.duration_ms));
    if (n.bytes) parts.push(formatBytes(n.bytes));
    const meta = parts.length ? `<span class="message-meta">${escapeHtml(parts.join(' · '))}</span>` : '';
    const title = n.title ? `<span class="message-title">${escapeHtml(n.title)}</span>` : '';
    return `<div class="message-entry message-${n.level}">
            <span class="message-ts">${escapeHtml(when)}</span>
            <span class="message-text">${title}${escapeHtml(n.message)}${meta}</span>
        </div>`;
}

async function renderMessageHistory() {
    const list = document.getElementById('message-history-list');
    if (!list) return;
    list.innerHTML = createLoading();
    let data;
    try {
        data = await api.getNotifications(100);
    } catch (e) {
        list.innerHTML = createErrorState('Failed to load messages: ' + e.message);
        return;
    }
    const entries = data.entries || [];
    if (entries.length === 0) {
        list.innerHTML = '<p class="text-muted">No messages yet.</p>';
        return;
    }
    list.innerHTML = entries.map(notificationMeta).join('');
}

async function refreshNotificationBadge() {
    const badge = document.getElementById('messages-badge');
    if (!badge || typeof api === 'undefined') return;
    try {
        const data = await api.getNotifications(1);
        const unread = data.unread || 0;
        badge.textContent = unread > 99 ? '99+' : String(unread);
        badge.style.display = unread > 0 ? '' : 'none';
    } catch (e) {
        // Badge is best-effort; leave it as-is.
    }
}

async function openMessageHistory() {
    showModal('message-history-modal');
    await renderMessageHistory();
    try {
        await api.markNotificationsRead();
    } catch (e) { /* ignore */ }
    refreshNotificationBadge();
}

async function clearMessageHistory() {
    try {
        await api.clearNotifications();
    } catch (e) { /* ignore */ }
    renderMessageHistory();
    refreshNotificationBadge();
}

// Format a millisecond duration as human-readable (e.g. 45s, 3m 5s, 2h 10m, 3d 4h).
function formatDuration(ms) {
    if (ms == null) return '';
    const total = Math.round(ms / 1000);
    if (total < 60) return `${total}s`;
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    if (mins < 60) return `${mins}m ${secs}s`;
    const hours = Math.floor(mins / 60);
    if (hours < 24) return `${hours}h ${mins % 60}m`;
    return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

// Format bytes to human readable
function formatBytes(bytes, decimals = 2) {
    if (!bytes || bytes === 0) return '0 Bytes';
    
    const k = 1024;
    const dm = decimals < 0 ? 0 : decimals;
    const sizes = ['Bytes', 'KB', 'MB', 'GB', 'TB', 'PB'];
    
    const i = Math.floor(Math.log(bytes) / Math.log(k));
    return parseFloat((bytes / Math.pow(k, i)).toFixed(dm)) + ' ' + sizes[i];
}

// Parse a server timestamp into a local Date
function toLocalDate(dateString) {
    if (!dateString) return null;
    let s = String(dateString).trim();
    // Server timestamps are UTC but serialized without a zone marker (the
    // SQLite round-trip drops it), so the browser would otherwise treat
    // them as local and show wall-clock UTC. Add the marker when missing;
    // strings that already carry a zone (e.g. client-stamped toISOString)
    // are left alone.
    if (s.includes('T') && !/[zZ]|[+-]\d{2}:?\d{2}$/.test(s)) s += 'Z';
    const date = new Date(s);
    return isNaN(date.getTime()) ? null : date;
}

// Format date
function formatDate(dateString) {
    if (!dateString) return 'Never';
    const date = toLocalDate(dateString);
    return date ? date.toLocaleString() : String(dateString);
}

// Backup-disk watcher events (removed / returned / replaced / ...)
const DISK_EVENT_TEXT = {
    removed: 'was removed',
    returned: 'was reconnected',
    replaced: 'was replaced by a different disk',
    changed: 'has a different filesystem than declared',
    restored: 'was reconnected (declared volume)',
};

function renderDiskEvents(el, events, limit, title) {
    if (!el) return;
    const list = (events || []).slice(0, limit || 10);
    if (!list.length) {
        el.innerHTML = '';
        el.style.display = 'none';
        return;
    }
    el.style.display = '';
    const heading = title === null ? '' :
        `<div class="disk-events-title"><i class="fas fa-clock-rotate-left"></i> ${title || 'Recent backup disk events'}</div>`;
    el.innerHTML = heading + list.map(ev => {
        const when = ev.at ? formatDate(ev.at) : '';
        const detail = ev.detail ? ` — ${escapeHtml(ev.detail)}` : '';
        const text = DISK_EVENT_TEXT[ev.kind] || ev.kind;
        return `<div class="disk-event disk-event-${escapeHtml(ev.kind)}">` +
            `<strong>${escapeHtml(ev.label || 'disk #' + ev.backup_disk_id)}</strong> ${text}${detail}` +
            (when ? ` <span class="text-muted">${when}</span>` : '') +
            `</div>`;
    }).join('');
}

// Create loading element
function createLoading() {
    return '<p class="loading"><i class="fas fa-spinner fa-spin"></i> Loading...</p>';
}

// Create empty state
function createEmptyState(message, link = null) {
    let html = `<p class="empty-state">${message}`;
    if (link) {
        html += ` <a href="${link.url}">${link.text}</a>`;
    }
    html += '</p>';
    return html;
}

// Create error state
function createErrorState(message) {
    return `<p class="error"><i class="fas fa-exclamation-circle"></i> ${message}</p>`;
}

// Confirm dialog
function confirmAction(message, onConfirm, onCancel = null) {
    if (confirm(message)) {
        onConfirm();
    } else if (onCancel) {
        onCancel();
    }
}

// Debounce function
function debounce(func, wait) {
    let timeout;
    return function executedFunction(...args) {
        const later = () => {
            clearTimeout(timeout);
            func(...args);
        };
        clearTimeout(timeout);
        timeout = setTimeout(later, wait);
    };
}

// Throttle function
function throttle(func, limit) {
    let inThrottle;
    return function(...args) {
        if (!inThrottle) {
            func.apply(this, args);
            inThrottle = true;
            setTimeout(() => inThrottle = false, limit);
        }
    };
}

// Simple event emitter
class EventEmitter {
    constructor() {
        this.events = {};
    }
    
    on(event, callback) {
        if (!this.events[event]) {
            this.events[event] = [];
        }
        this.events[event].push(callback);
    }
    
    off(event, callback) {
        if (!this.events[event]) return;
        this.events[event] = this.events[event].filter(cb => cb !== callback);
    }
    
    emit(event, ...args) {
        if (!this.events[event]) return;
        this.events[event].forEach(callback => callback(...args));
    }
}

// Create global event emitter
const events = new EventEmitter();

// Shared device picker used by pool vdev selection and backup-disk declaration.
// Options:
//   single                 input type: radio (single) vs checkbox (multi)
//   excludeOsDisks         skip OS disks entirely (backup declare)
//   alwaysAllowWholeDisk   always offer the whole disk, even when partitioned
//   disabledWhole          Set of disk ids whose whole disk is unavailable
//   disabledPartitions     Map<diskId, Set<slotUuid>> of unavailable partitions
window.DevicePicker = {
    render(container, opts) {
        container.innerHTML = this.renderHtml(opts);
    },

    clear(container) {
        container.querySelectorAll('.device-pick-radio:checked, .device-pick-cb:checked')
            .forEach(el => { el.checked = false; });
    },

    renderHtml({ disks, partitionsByDisk, single = false, excludeOsDisks = false,
                 alwaysAllowWholeDisk = false, disabledWhole, disabledPartitions,
                 hideUsed = false }) {
        const wholeUsed = disabledWhole || new Set();
        const partUsed = disabledPartitions || {};
        const cls = single ? 'device-pick-radio' : 'device-pick-cb';
        const type = single ? 'radio' : 'checkbox';

        const rows = [];
        for (const disk of disks) {
            if (disk.status === 'dead') continue;
            if (excludeOsDisks && disk.is_os_disk) continue;
            const parts = partitionsByDisk[disk.id] || [];
            const diskIdKey = String(disk.id);
            const usedParts = partUsed[diskIdKey] || new Set();

            const wholeDisabled = wholeUsed.has(diskIdKey)
                || parts.some(p => usedParts.has(p.slot_uuid));
            if (!(hideUsed && wholeDisabled)
                && (alwaysAllowWholeDisk || parts.length === 0)) {
                rows.push(this._labelHtml({
                    cls, type, disabled: wholeDisabled, key: diskIdKey,
                    main: disk.device_name,
                    sub: `${formatBytes(disk.size_bytes)} ${disk.disk_type || ''}`,
                    tag: 'whole disk',
                    group: single ? 'device-pick-radio' : null,
                }));
            }

            for (const p of parts) {
                const disabled = (disk.is_os_disk && p.reserved)
                    || wholeUsed.has(diskIdKey)
                    || usedParts.has(p.slot_uuid);
                if (hideUsed && disabled) continue;
                rows.push(this._labelHtml({
                    cls, type, disabled, key: `${diskIdKey}:${p.slot_uuid}`,
                    main: `${disk.device_name} p${p.number}`,
                    sub: formatBytes(p.size_bytes),
                    tag: (disk.is_os_disk && p.reserved)
                        ? 'reserved (OS)'
                        : (p.slot_uuid || '').substring(0, 8) + '...',
                    group: single ? 'device-pick-radio' : null,
                }));
            }
        }

        if (rows.length === 0) {
            return '<p class="empty-state">No available devices.</p>';
        }
        return rows.join('');
    },

    _labelHtml({ cls, type, disabled, key, main, sub, tag, group }) {
        return `
        <label class="device-picker-item" style="display:flex;align-items:center;gap:8px;padding:6px 0;cursor:${disabled ? 'not-allowed' : 'pointer'};opacity:${disabled ? '0.4' : '1'}">
            <input type="${type}" class="${cls}" value="${key}" ${group ? `name="${group}"` : ''} ${disabled ? 'disabled' : ''}>
            <span style="flex:1">
                <span>${main}</span>
                <small class="text-muted" style="margin-left:8px">${sub}</small>
            </span>
            <small class="text-muted">${tag}</small>
        </label>`;
    },

    selectedKeys(container) {
        return [...container.querySelectorAll('.device-pick-radio:checked, .device-pick-cb:checked')]
            .map(el => el.value);
    },
};

document.addEventListener('DOMContentLoaded', function () {
    const messagesBtn = document.getElementById('messages-btn');
    if (messagesBtn) messagesBtn.addEventListener('click', openMessageHistory);
    const clearBtn = document.getElementById('messages-clear-btn');
    if (clearBtn) clearBtn.addEventListener('click', clearMessageHistory);
    const tasksNav = document.getElementById('active-tasks-nav');
    if (tasksNav) tasksNav.addEventListener('click', (e) => {
        e.preventDefault();
        openActiveTasks();
    });
});
