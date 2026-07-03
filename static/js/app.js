/**
 * Outreach Automation - Global JS utilities
 * Works with Alpine.js and HTMX
 */

// Toast notification system
window.toast = function(message, type = 'info', duration = 3000) {
    let container = document.querySelector('.toast-container');
    if (!container) {
        container = document.createElement('div');
        container.className = 'toast-container';
        document.body.appendChild(container);
    }
    const el = document.createElement('div');
    el.className = `toast toast-${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => { el.remove(); }, duration);
};

// HTMX global error handler
document.addEventListener('htmx:responseError', (e) => {
    const status = e.detail.xhr.status;
    let msg = '请求失败';
    try {
        const data = JSON.parse(e.detail.xhr.responseText);
        msg = data.detail || msg;
    } catch (_) {}
    toast(`错误 ${status}: ${msg}`, 'error');
});

// HTMX afterRequest: show success toast if response has x-toast header
document.addEventListener('htmx:afterRequest', (e) => {
    const header = e.detail.xhr.getResponseHeader('X-Toast');
    if (header) {
        toast(header, 'success');
    }
});

// Utility: format datetime for display
window.formatDT = function(isoStr) {
    if (!isoStr) return '-';
    const d = new Date(isoStr);
    return d.toLocaleString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
};

// Utility: status badge class mapping
window.badgeClass = function(status) {
    const map = {
        'pending': 'badge-pending', 'running': 'badge-running', 'completed': 'badge-completed',
        'failed': 'badge-failed', 'approved': 'badge-completed', 'rejected': 'badge-failed',
        '草稿': 'badge-draft', '运行中': 'badge-running', '已暂停': 'badge-paused',
        '已停止': 'badge-stopped', '已完成': 'badge-completed', '异常': 'badge-failed',
        '未触达': 'badge-pending', '已发送': 'badge-sent', '已回复': 'badge-replied',
        '退信': 'badge-bounced', '无效': 'badge-failed', '忽略': 'badge-stopped',
        'sent': 'badge-sent', 'replied': 'badge-replied', 'bounced': 'badge-bounced',
    };
    return map[status] || 'badge-pending';
};

// Utility: confirm action
window.confirmAction = function(msg) {
    return confirm(msg || '确定执行此操作？');
};

// Utility: POST/PUT/DELETE JSON helper
window.apiCall = async function(url, method = 'GET', body = null) {
    const opts = { method, headers: { 'Content-Type': 'application/json' }, cache: 'no-store' };
    if (body) opts.body = JSON.stringify(body);
    const resp = await fetch(url, opts);
    if (!resp.ok) {
        let detail = '请求失败';
        try { const d = await resp.json(); detail = d.detail || detail; } catch (_) {}
        throw new Error(detail);
    }
    const ct = resp.headers.get('content-type') || '';
    if (ct.includes('json')) return resp.json();
    return resp.text();
};
