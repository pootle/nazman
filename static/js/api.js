// API Client for NAZMan
class NasManAPI {
    constructor(baseUrl = '') {
        this.baseUrl = baseUrl;
        this.token = localStorage.getItem('nazman_token');
        this._loginResolvers = [];
        this._loginActive = false;
    }

    async request(method, path, data = null) {
        const headers = {
            'Content-Type': 'application/json'
        };

        if (this.token) {
            headers['Authorization'] = `Bearer ${this.token}`;
        }

        const options = {
            method,
            headers
        };

        if (data && (method === 'POST' || method === 'PUT' || method === 'PATCH')) {
            options.body = JSON.stringify(data);
        }

        const response = await fetch(`${this.baseUrl}${path}`, options);

        if (response.status === 401) {
            const stored = localStorage.getItem('nazman_token');
            if (stored && stored !== this.token) {
                // A login in another tab superseded our stale in-memory token;
                // adopt the shared one and replay instead of clobbering it.
                this.token = stored;
                return this.request(method, path, data);
            }
            // Our token (or the absence of one) is genuinely invalid; drop it
            // so we prompt. Only removes the stored copy when it is ours.
            this.logout();
            await this._requireAuth();
            // Retry once with the (now-present) token.
            return this.request(method, path, data);
        }

        if (!response.ok) {
            const error = await response.json().catch(() => ({ detail: 'Request failed' }));
            const err = new Error(error.detail || 'Request failed');
            err.status = response.status;
            throw err;
        }

        return response.json();
    }

    // System
    async getSystemStatus() {
        return this.request('GET', '/api/system/status');
    }

    async getSystemMetrics() {
        return this.request('GET', '/api/system/metrics');
    }

    async getCommandLog({ type, status } = {}) {
        const params = new URLSearchParams();
        if (type) params.set('type', type);
        if (status) params.set('status', status);
        const qs = params.toString();
        return this.request('GET', `/api/system/command-log${qs ? '?' + qs : ''}`);
    }

    // Monitoring
    async getMonitoringSummary() {
        return this.request('GET', '/api/monitoring/summary');
    }

    async getMonitoringHistory(pool, metric, days, device = null) {
        let q = `/api/monitoring/history?pool=${encodeURIComponent(pool)}&metric=${encodeURIComponent(metric)}&days=${days}`;
        if (device) q += `&device=${encodeURIComponent(device)}`;
        return this.request('GET', q);
    }

    async getLoggingState() {
        return this.request('GET', '/api/monitoring/logging');
    }

    async setLoggingEnabled(pool, enabled) {
        return this.request('POST', `/api/monitoring/logging?pool=${encodeURIComponent(pool)}&enabled=${enabled}`);
    }

    // Disks
    async getDisks() {
        return this.request('GET', '/api/disks/');
    }

    async getDiskWatch() {
        return this.request('GET', '/api/disks/watch');
    }

    async getDisk(id) {
        return this.request('GET', `/api/disks/${id}`);
    }

    async getDiskHealth(id) {
        return this.request('GET', `/api/disks/${id}/health`);
    }

    async getDiskPartitions(diskId) {
        return this.request('GET', `/api/disks/${diskId}/partitions`);
    }

    async wipeDisk(diskId) {
        return this.request('POST', `/api/disks/${diskId}/wipe`);
    }

    async partitionDisk(diskId, data) {
        return this.request('POST', `/api/disks/${diskId}/partition`, data);
    }

    async batchPartitionDisks(data) {
        return this.request('POST', '/api/disks/batch-partition', data);
    }

    async batchWipeDisks(data) {
        return this.request('POST', '/api/disks/batch-wipe', data);
    }

    async updateDisk(diskId, data) {
        return this.request('PATCH', `/api/disks/${diskId}`, data);
    }

    async deleteDisk(diskId) {
        return this.request('DELETE', `/api/disks/${diskId}`);
    }

    async testDisk(diskId, opts = {}) {
        return this.request('POST', `/api/disks/${diskId}/test`, {
            two_pattern: opts.twoPattern !== false,
            retain_knowledge: !!opts.retainKnowledge
        });
    }

    async secureWipeDisk(diskId, opts = {}) {
        return this.request('POST', `/api/disks/${diskId}/secure-wipe`, {
            retain_knowledge: !!opts.retainKnowledge
        });
    }

    async cancelDiskJob(diskId) {
        return this.request('POST', `/api/disks/${diskId}/cancel-job`);
    }

    async findDisk(diskId, on) {
        return this.request('POST', `/api/disks/${diskId}/find`, { on });
    }

    async resurrectDisk(diskId) {
        return this.request('POST', `/api/disks/${diskId}/resurrect`);
    }

    // Pools
    async getPools() {
        return this.request('GET', '/api/pools/');
    }

    async getPoolStatus(name) {
        return this.request('GET', `/api/pools/${name}`);
    }

    async getPoolDestroyInfo(name) {
        return this.request('GET', `/api/pools/${name}/destroy-info`);
    }

    async createPool(data) {
        return this.request('POST', '/api/pools/', data);
    }

    async scrubPool(name) {
        return this.request('POST', `/api/pools/${name}/scrub`);
    }

    async exportPool(name) {
        return this.request('POST', `/api/pools/${name}/export`);
    }

    async importPool(name) {
        return this.request('POST', `/api/pools/${name}/import`);
    }

    async destroyPool(name) {
        return this.request('DELETE', `/api/pools/${name}`);
    }

    async removeDevice(poolName, devicePath) {
        return this.request('DELETE', `/api/pools/${poolName}/devices/${devicePath}`);
    }

    // Datasets
    async getDatasets(poolName = null) {
        const params = poolName ? `?pool_name=${poolName}` : '';
        return this.request('GET', `/api/datasets/${params}`);
    }

    async getDataset(name) {
        return this.request('GET', `/api/datasets/${name}`);
    }

    async createDataset(data) {
        return this.request('POST', '/api/datasets/', data);
    }

    async updateDataset(name, data) {
        return this.request('PUT', `/api/datasets/${name}`, data);
    }

    async destroyDataset(name, recursive = false) {
        return this.request('DELETE', `/api/datasets/${name}?recursive=${recursive}`);
    }

    // NFS
    async getNfsExports() {
        return this.request('GET', '/api/nfs/');
    }

    async getActiveExports() {
        return this.request('GET', '/api/nfs/active');
    }

    async createNfsExport(data) {
        return this.request('POST', '/api/nfs/', data);
    }

    async updateNfsExport(name, data) {
        return this.request('PUT', `/api/nfs/${name}`, data);
    }

    async deleteNfsExport(name) {
        return this.request('DELETE', `/api/nfs/${name}`);
    }

    async getNfsPresence() {
        return this.request('GET', '/api/nfs/presence');
    }

    async installNfs() {
        return this.request('POST', '/api/nfs/install');
    }

    // PC backups
    async getPcBackups() {
        return this.request('GET', '/api/pc-backups');
    }

    async createPcBackup(data) {
        return this.request('POST', '/api/pc-backups', data);
    }

    async updatePcBackup(id, data) {
        return this.request('PATCH', `/api/pc-backups/${id}`, data);
    }

    async deletePcBackup(id, destroyDataset = false) {
        const qs = destroyDataset ? '?destroy_dataset=true' : '';
        return this.request('DELETE', `/api/pc-backups/${id}${qs}`);
    }

    // SMB
    async getSmbPresence() {
        return this.request('GET', '/api/smb/presence');
    }

    async installSmb() {
        return this.request('POST', '/api/smb/install');
    }

    async getSmbShares() {
        return this.request('GET', '/api/smb/');
    }

    async createSmbShare(data) {
        return this.request('POST', '/api/smb/', data);
    }

    async updateSmbShare(name, data) {
        return this.request('PUT', `/api/smb/${name}`, data);
    }

    async deleteSmbShare(name) {
        return this.request('DELETE', `/api/smb/${name}`);
    }

    // Snapshots
    async getSnapshots(datasetName = null) {
        const params = datasetName ? `?dataset_name=${datasetName}` : '';
        return this.request('GET', `/api/snapshots/${params}`);
    }

    async createSnapshot(data) {
        return this.request('POST', '/api/snapshots/', data);
    }

    async destroySnapshot(name) {
        return this.request('DELETE', `/api/snapshots/${name}`);
    }

    // Backup
    async listConfigBundles() {
        return this.request('GET', '/api/backup/bundles');
    }

    async restoreBackup(commitHash) {
        return this.request('POST', '/api/backup/restore', { commit_hash: commitHash });
    }

    // ZFS data backup
    async listBackupDisks() {
        return this.request('GET', '/api/backup-zfs/disks');
    }

    async backupDiskUsed() {
        return this.request('GET', '/api/backup-zfs/disks/used');
    }

    async declareBackupDisk(diskId, confirm, slotUuid, label, wipeRaid, backupSetId = null) {
        return this.request('POST', `/api/backup-zfs/disks/${diskId}/declare`, {
            confirm,
            slot_uuid: slotUuid || null,
            label: label || null,
            wipe_raid: !!wipeRaid,
            backup_set_id: backupSetId,
        });
    }

    async backupDiskRaidInfo(diskId, slotUuid) {
        const params = slotUuid ? `?slot_uuid=${encodeURIComponent(slotUuid)}` : '';
        return this.request('GET', `/api/backup-zfs/disks/${diskId}/raid-info${params}`);
    }

    async mountBackupDisk(id) {
        return this.request('POST', `/api/backup-zfs/disks/${id}/mount`);
    }

    async unmountBackupDisk(id) {
        return this.request('POST', `/api/backup-zfs/disks/${id}/unmount`);
    }

    async scanBackupDisk(id) {
        return this.request('POST', `/api/backup-zfs/disks/${id}/scan`);
    }

    async wakeBackupDisk(id) {
        return this.request('POST', `/api/backup-zfs/disks/${id}/wake`);
    }

    async updateBackupDisk(id, payload) {
        return this.request('PATCH', `/api/backup-zfs/disks/${id}`, payload);
    }

    async deleteBackupDisk(id) {
        return this.request('DELETE', `/api/backup-zfs/disks/${id}`);
    }

    async listBackupRuns(groupId = null, limit = null) {
        const params = new URLSearchParams();
        if (groupId) params.set('group_id', groupId);
        if (limit) params.set('limit', limit);
        const qs = params.toString();
        return this.request('GET', `/api/backup-zfs/runs${qs ? `?${qs}` : ''}`);
    }

    async restoreBackupRun(runId, datasetName) {
        return this.request('POST', `/api/backup-zfs/runs/${runId}/restore`, { target_dataset: datasetName });
    }

    async getDiskManifest(backupDiskId) {
        return this.request('GET', `/api/backup-zfs/disks/${backupDiskId}/manifest`);
    }

    async rebuildDiskManifest(backupDiskId) {
        return this.request('POST', `/api/backup-zfs/disks/${backupDiskId}/rebuild-manifest`);
    }

    async listDiskStreams(backupDiskId) {
        return this.request('GET', `/api/backup-zfs/disks/${backupDiskId}/streams`);
    }

    async restoreFromFile(backupDiskId, streamFile, datasetName, force = false) {
        return this.request('POST', '/api/backup-zfs/restore-file', {
            stream_file: streamFile, target_dataset: datasetName, force
        });
    }

    // Backup groups (datasets, sets, disk chains, sessions)
    async listBackupGroups() {
        return this.request('GET', '/api/backup-groups');
    }

    async getBackupGroup(groupId) {
        return this.request('GET', `/api/backup-groups/${groupId}`);
    }

    async createBackupGroup(payload) {
        return this.request('POST', '/api/backup-groups', payload);
    }

    async updateBackupGroup(groupId, payload) {
        return this.request('PATCH', `/api/backup-groups/${groupId}`, payload);
    }

    async deleteBackupGroup(groupId) {
        return this.request('DELETE', `/api/backup-groups/${groupId}`);
    }

    async addGroupDataset(groupId, datasetName) {
        return this.request('POST', `/api/backup-groups/${groupId}/datasets`, { dataset_name: datasetName });
    }

    async removeGroupDataset(groupId, datasetName) {
        return this.request('DELETE', `/api/backup-groups/${groupId}/datasets/${datasetName}`);
    }

    async createGroupSet(groupId, payload) {
        return this.request('POST', `/api/backup-groups/${groupId}/sets`, payload || {});
    }

    async listGroupSets(groupId) {
        return this.request('GET', `/api/backup-groups/${groupId}/sets`);
    }

    async getSetBackups(groupId, setId) {
        return this.request('GET', `/api/backup-groups/${groupId}/sets/${setId}/backups`);
    }

    async updateGroupSet(groupId, setId, payload) {
        return this.request('PATCH', `/api/backup-groups/${groupId}/sets/${setId}`, payload);
    }

    async deleteGroupSet(groupId, setId) {
        return this.request('DELETE', `/api/backup-groups/${groupId}/sets/${setId}`);
    }

    async activateGroupSet(groupId, setId) {
        return this.request('POST', `/api/backup-groups/${groupId}/sets/${setId}/activate`);
    }

    async addSetDisk(groupId, setId, backupDiskId) {
        return this.request('POST', `/api/backup-groups/${groupId}/sets/${setId}/disks/${backupDiskId}`);
    }

    async removeSetDisk(groupId, setId, backupDiskId) {
        return this.request('DELETE', `/api/backup-groups/${groupId}/sets/${setId}/disks/${backupDiskId}`);
    }

    async activateBackupDisk(groupId, setId, backupDiskId) {
        return this.request('POST', `/api/backup-groups/${groupId}/sets/${setId}/disks/${backupDiskId}/activate`);
    }

    async advanceGroupSet(groupId, setId) {
        return this.request('POST', `/api/backup-groups/${groupId}/sets/${setId}/advance`);
    }

    async runBackupGroup(groupId, backupType = 'full') {
        return this.request('POST', `/api/backup-groups/${groupId}/backup`, { backup_type: backupType });
    }

    async listGroupSessions(groupId) {
        return this.request('GET', `/api/backup-groups/${groupId}/sessions`);
    }

    async listAllBackupSessions() {
        return this.request('GET', '/api/backup-groups/sessions/all');
    }

    async respondBackupSession(sessionId, action) {
        return this.request('POST', `/api/backup-groups/sessions/${sessionId}/respond`, { action });
    }

    // Disk partition layout (system rebuild)
    async recreatePartitions(diskId, partitions) {
        return this.request('POST', `/api/disks/${diskId}/recreate-partitions`, { partitions });
    }

    // System restore / rebuild
    // A "set" here is a backup set discovered on attached media. Its chain may
    // span several volumes, all of which must be attached to restore it.
    async listBackupSets() {
        return this.request('GET', '/api/system-restore/sets');
    }

    async getBackupSet(setId) {
        return this.request('GET', `/api/system-restore/sets/${encodeURIComponent(setId)}`);
    }

    async planPoolMapping(setId, poolName) {
        return this.request('GET', `/api/system-restore/sets/${encodeURIComponent(setId)}/pools/${encodeURIComponent(poolName)}/plan`);
    }

    async createPoolFromBackup(setId, poolName, vdevs) {
        return this.request('POST', `/api/system-restore/sets/${encodeURIComponent(setId)}/pools/${encodeURIComponent(poolName)}/create`, { vdevs });
    }

    async getDatasetRestorePlan(setId) {
        return this.request('GET', `/api/system-restore/sets/${encodeURIComponent(setId)}/datasets/plan`);
    }

    async getRequiredMedia(setId) {
        return this.request('GET', `/api/system-restore/sets/${encodeURIComponent(setId)}/media`);
    }

    async restoreDatasets(setId, selections, mediaFsUuid = null) {
        const payload = { selections };
        if (mediaFsUuid) payload.media_fs_uuid = mediaFsUuid;
        return this.request('POST', `/api/system-restore/sets/${encodeURIComponent(setId)}/datasets/restore`, payload);
    }

    async getRestoreProgress(setId) {
        return this.request('GET', `/api/system-restore/sets/${encodeURIComponent(setId)}/restore/progress`);
    }

    async restoreSetConfig(setId, configId) {
        return this.request('POST', `/api/system-restore/sets/${encodeURIComponent(setId)}/config/restore`, { config_id: configId });
    }

    async adoptSetMedia(setId) {
        return this.request('POST', `/api/system-restore/sets/${encodeURIComponent(setId)}/adopt`);
    }

    async rebuildSetSchedules(setId) {
        return this.request('POST', `/api/system-restore/sets/${encodeURIComponent(setId)}/rebuild-schedules`);
    }

    // Alerts
    async getAlertsConfig() {
        return this.request('GET', '/api/alerts/config');
    }

    async updateAlertsConfig(data) {
        return this.request('PUT', '/api/alerts/config', data);
    }

    async sendTestAlert(message = null) {
        return this.request('POST', '/api/alerts/test', { message });
    }

    async getAlertHistory(limit = 20) {
        return this.request('GET', `/api/alerts/history?limit=${limit}`);
    }

    // Notifications journal
    async getNotifications(limit = 100, sinceId = null, unreadOnly = false) {
        const params = new URLSearchParams({ limit: String(limit) });
        if (sinceId != null) params.set('since_id', String(sinceId));
        if (unreadOnly) params.set('unread_only', 'true');
        return this.request('GET', `/api/notifications?${params.toString()}`);
    }

    async postNotification(data) {
        return this.request('POST', '/api/notifications', data);
    }

    async markNotificationsRead(ids = null) {
        return this.request('POST', '/api/notifications/read', { ids });
    }

    async clearNotifications() {
        return this.request('DELETE', '/api/notifications');
    }

    // Long-running tasks
    async getActiveTasks() {
        return this.request('GET', '/api/tasks/active');
    }

    // Authentication
    async login(password) {
        const response = await fetch(`${this.baseUrl}/api/auth/login`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password })
        });

        if (response.ok) {
            const data = await response.json();
            this.token = data.token;
            localStorage.setItem('nazman_token', data.token);
            return true;
        }
        return false;
    }

    logout() {
        this.token = null;
        localStorage.removeItem('nazman_token');
        const logoutBtn = document.getElementById('logout-btn');
        if (logoutBtn) logoutBtn.style.display = 'none';
    }

    _hasToken() {
        return Boolean(this.token);
    }

    _requireAuth() {
        // If we already have a (valid) token, nothing to wait on.
        if (this._hasToken()) {
            return Promise.resolve();
        }
        // Queue a promise that resolves once the user signs in successfully.
        return new Promise((resolve) => {
            this._loginResolvers.push(resolve);
            this._showLoginModal();
        });
    }

    _showLoginModal() {
        const modal = document.getElementById('login-modal');
        const password = document.getElementById('login-password');
        const errorEl = document.getElementById('login-error');
        const loginBtn = document.getElementById('login-btn');

        if (!modal || !password || !loginBtn) {
            return;
        }
        // Re-show even when a previous display is still flagged active:
        // queued requests are waiting on a login, and a modal hidden by
        // some other path can never deliver it.
        if (this._loginActive && modal.style.display !== 'none') {
            return;
        }
        this._loginActive = true;

        const hideError = () => { if (errorEl) errorEl.style.display = 'none'; };

        const doLogin = async () => {
            hideError();
            loginBtn.disabled = true;
            const ok = await this.login(password.value);
            loginBtn.disabled = false;
            if (ok) {
                modal.style.display = 'none';
                password.value = '';
                this._loginActive = false;
                const resolvers = this._loginResolvers.splice(0);
                resolvers.forEach((r) => r());
            } else {
                if (errorEl) {
                    errorEl.textContent = 'Invalid password.';
                    errorEl.style.display = 'block';
                }
                password.focus();
            }
        };

        loginBtn.onclick = doLogin;
        password.onkeydown = (e) => {
            if (e.key === 'Enter') doLogin();
            hideError();
        };

        modal.style.display = 'flex';
        password.focus();
    }

    showLoginModal() {
        this._showLoginModal();
    }
}

const api = new NasManAPI();

// Propagate sign-in / sign-out across tabs: a login in one tab immediately
// replaces the stale in-memory token in every other open tab, so background
// pollers stop acting on expired credentials.
window.addEventListener('storage', (e) => {
    if (e.key !== 'nazman_token') {
        return;
    }
    api.token = e.newValue;
    const logoutBtn = document.getElementById('logout-btn');
    if (logoutBtn) {
        logoutBtn.style.display = api.token ? '' : 'none';
    }
});
