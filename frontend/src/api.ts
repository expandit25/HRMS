const BASE_URL = import.meta.env.VITE_API_BASE_URL || '/api';

// Keep short-lived access token strictly in memory (never in localStorage)
let _accessToken: string | null = null;
let _refreshPromise: Promise<boolean> | null = null;

// Clean up any legacy localStorage token left from earlier builds
try {
  localStorage.removeItem('expandit_auth_token');
} catch {
  // ignore storage access errors
}

export function getAuthToken(): string | null {
  return _accessToken;
}

export function setAuthToken(token: string) {
  _accessToken = token;
}

export function removeAuthToken() {
  _accessToken = null;
  try {
    localStorage.removeItem('expandit_auth_token');
  } catch {
    // ignore
  }
}

async function tryRefreshAccessToken(): Promise<boolean> {
  if (_refreshPromise) return _refreshPromise;
  _refreshPromise = (async () => {
    try {
      const res = await fetch(`${BASE_URL}/auth/refresh`, {
        method: 'POST',
        credentials: 'include',
      });
      if (!res.ok) {
        removeAuthToken();
        return false;
      }
      const data = await res.json();
      if (data?.access_token) {
        setAuthToken(data.access_token);
        return true;
      }
      return false;
    } catch {
      return false;
    } finally {
      _refreshPromise = null;
    }
  })();
  return _refreshPromise;
}

async function request<T>(endpoint: string, options: RequestInit = {}, _retried = false): Promise<T> {
  const token = getAuthToken();
  const headers = new Headers(options.headers || {});

  if (token && !headers.has('Authorization')) {
    headers.set('Authorization', `Bearer ${token}`);
  }

  if (!(options.body instanceof FormData) && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  const response = await fetch(`${BASE_URL}${endpoint}`, {
    ...options,
    credentials: 'include',
    headers,
  });

  if (response.status === 401 && !_retried && !endpoint.startsWith('/auth/login') && !endpoint.startsWith('/auth/refresh')) {
    const refreshed = await tryRefreshAccessToken();
    if (refreshed) {
      return request<T>(endpoint, options, true);
    }
  }

  if (!response.ok) {
    let errorDetail = 'An unexpected error occurred';
    try {
      const data = await response.json();
      errorDetail = data.detail || errorDetail;
    } catch {
      errorDetail = response.statusText;
    }
    throw new Error(errorDetail);
  }

  return response.json();
}

export const api = {
  // Auth
  async login(username: string, password: string) {
    const formData = new URLSearchParams();
    formData.append('username', username);
    formData.append('password', password);

    const res = await fetch(`${BASE_URL}/auth/login`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: formData,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || 'Login failed');
    }
    const data = await res.json();
    setAuthToken(data.access_token);
    return data;
  },

  async refreshSession(): Promise<boolean> {
    return tryRefreshAccessToken();
  },

  async logout() {
    try {
      await fetch(`${BASE_URL}/auth/logout`, {
        method: 'POST',
        credentials: 'include',
      });
    } finally {
      removeAuthToken();
    }
  },

  async getSessions() {
    return request<any[]>('/auth/sessions');
  },

  async revokeAllSessions() {
    const res = await request<{ message: string }>('/auth/sessions/revoke-all', {
      method: 'POST',
    });
    removeAuthToken();
    return res;
  },

  async adminInitiatePasswordReset(userId: number) {
    return request<{ message: string; user_id: number; expires_at: string; dev_reset_token?: string }>(
      `/auth/admin/users/${userId}/initiate-reset`,
      { method: 'POST' }
    );
  },

  async completePasswordReset(token: string, newPassword: string) {
    return request<{ message: string }>('/auth/reset-password', {
      method: 'POST',
      body: JSON.stringify({ token, new_password: newPassword }),
    });
  },

  async setInitialPassword(newPassword: string, confirmPassword: string) {
    const data = await request<any>('/auth/set-initial-password', {
      method: 'POST',
      body: JSON.stringify({ new_password: newPassword, confirm_password: confirmPassword }),
    });
    if (data?.access_token) {
      setAuthToken(data.access_token);
    }
    return data;
  },

  async getMe() {
    return request<any>('/auth/me');
  },

  async changePassword(oldPassword: string, newPassword: string) {
    return request<{ message: string }>('/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
    });
  },

  // Users, RBAC & Employee Account Provisioning
  async getUsers(params: { role?: string; status_filter?: string; search?: string } = {}) {
    const q = new URLSearchParams();
    if (params.role && params.role !== 'ALL') q.append('role', params.role);
    if (params.status_filter && params.status_filter !== 'ALL') q.append('status_filter', params.status_filter);
    if (params.search) q.append('search', params.search);
    return request<any[]>(`/users?${q.toString()}`);
  },

  async getRolesCatalog() {
    return request<Array<{ name: string; description: string; permissions: string[] }>>('/users/roles');
  },

  async createUserAccount(payload: { email: string; username?: string; role: string; password?: string }) {
    return request<any>('/users', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async updateUserRole(userId: number, role: string) {
    return request<{ message: string; user_id: number; role: string }>(`/users/${userId}/role`, {
      method: 'PATCH',
      body: JSON.stringify({ role }),
    });
  },

  async toggleUserStatus(userId: number) {
    return request<{ message: string; user_id: number; account_status: string }>(`/users/${userId}/toggle-status`, {
      method: 'POST',
    });
  },

  async getProvisioningDryRun() {
    return request<any>('/users/provisioning/dry-run');
  },

  async provisionEmployeeAccount(employeeId: string) {
    return request<any>(`/users/provision-employee/${employeeId}`, {
      method: 'POST',
    });
  },

  // Authenticated Employee Self-Service (/api/me)
  async getMyDashboard(startDate?: string, endDate?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    return request<any>(`/me/dashboard?${q.toString()}`);
  },

  async getMyProfile() {
    return request<any>('/me/profile');
  },

  async updateMyProfile(payload: {
    phone_number?: string;
    personal_email?: string;
    current_address?: string;
    permanent_address?: string;
    blood_group?: string;
    bio?: string;
  }) {
    return request<{ message: string }>('/me/profile', {
      method: 'PATCH',
      body: JSON.stringify(payload),
    });
  },

  async myCheckIn(dayType: string = 'FULL_DAY') {
    return request<any>('/me/attendance/check-in', {
      method: 'POST',
      body: JSON.stringify({ day_type: dayType }),
    });
  },

  async myCheckOut() {
    return request<any>('/me/attendance/check-out', {
      method: 'POST',
    });
  },

  async submitMyLeave(formData: FormData) {
    return request<any>('/me/leaves', {
      method: 'POST',
      body: formData,
    });
  },

  async getMyLeaveBalances(year?: number) {
    const q = year ? `?year=${year}` : '';
    return request<any>(`/me/leave-balances${q}`);
  },

  async cancelMyLeave(requestId: number, reason?: string) {
    return request<{ message: string; request_id: number; status: string }>(`/me/leaves/${requestId}/cancel`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    });
  },

  async getMyTeam() {
    return request<any[]>('/me/team');
  },

  async getMyDocuments() {
    return request<any[]>('/me/documents');
  },

  async uploadMyDocument(formData: FormData) {
    return request<any>('/me/documents', {
      method: 'POST',
      body: formData,
    });
  },

  async downloadMyDocument(docId: number, filename?: string) {
    return this.downloadFile(`${BASE_URL}/me/documents/${docId}/download`, filename || `document_${docId}`);
  },

  async addMyEmergencyContact(payload: { contact_name: string; relationship_type: string; phone_number: string }) {
    return request<any>('/me/emergency-contacts', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async deleteMyEmergencyContact(contactId: number) {
    return request<{ message: string }>(`/me/emergency-contacts/${contactId}`, {
      method: 'DELETE',
    });
  },

  // Recruitment, Onboarding & Intern Management
  async getJobOpenings(statusFilter?: string) {
    const q = statusFilter && statusFilter !== 'ALL' ? `?status_filter=${statusFilter}` : '';
    return request<any[]>(`/hr/jobs${q}`);
  },

  async createJobOpening(payload: { title: string; department: string; employment_type: string; vacancies: number; description?: string }) {
    return request<any>('/hr/jobs', { method: 'POST', body: JSON.stringify(payload) });
  },

  async getCandidates() {
    return request<any[]>('/hr/candidates');
  },

  async createCandidate(payload: { full_name: string; email: string; phone?: string; candidate_type: string; source?: string }) {
    return request<any>('/hr/candidates', { method: 'POST', body: JSON.stringify(payload) });
  },

  async getApplications(stage?: string) {
    const q = stage && stage !== 'ALL' ? `?stage=${stage}` : '';
    return request<any[]>(`/hr/applications${q}`);
  },

  async createApplication(payload: { candidate_id: number; job_opening_id: number; notes?: string }) {
    return request<any>('/hr/applications', { method: 'POST', body: JSON.stringify(payload) });
  },

  async updateApplicationStage(appId: number, stage: string) {
    return request<any>(`/hr/applications/${appId}/stage`, { method: 'PATCH', body: JSON.stringify({ stage }) });
  },

  async convertApplicationToEmployee(
    appId: number,
    payload: { employee_id: string; employee_number: string; work_email: string; designation: string; date_of_joining: string; employment_status?: string }
  ) {
    return request<any>(`/hr/applications/${appId}/convert-to-employee`, { method: 'POST', body: JSON.stringify(payload) });
  },

  async getOnboardingTasks(employeeId?: string) {
    const q = employeeId ? `?employee_id=${encodeURIComponent(employeeId)}` : '';
    return request<any[]>(`/hr/onboarding/tasks${q}`);
  },

  async updateOnboardingTask(taskId: number, status: 'PENDING' | 'COMPLETED') {
    return request<any>(`/hr/onboarding/tasks/${taskId}`, { method: 'PATCH', body: JSON.stringify({ status }) });
  },

  // Official Letterhead Templates & Letters
  async getDocumentTemplates(documentType?: string) {
    const q = documentType && documentType !== 'ALL' ? `?document_type=${documentType}` : '';
    return request<any[]>(`/hr/document-templates${q}`);
  },

  async uploadDocumentTemplate(formData: FormData) {
    return request<any>('/hr/document-templates/upload', { method: 'POST', body: formData });
  },

  async activateDocumentTemplate(templateId: number) {
    return request<any>(`/hr/document-templates/${templateId}/activate`, { method: 'POST' });
  },

  async deleteDocumentTemplate(templateId: number) {
    return request<{ message: string; archived: boolean; id: number }>(
      `/hr/document-templates/${templateId}`,
      { method: 'DELETE' }
    );
  },

  async previewDocumentTemplate(templateId: number) {
    return request<any>(`/hr/document-templates/${templateId}/preview`);
  },

  async downloadDocumentTemplate(templateId: number, filename?: string) {
    return this.downloadFile(`${BASE_URL}/documents/templates/${templateId}/download`, filename || `template_${templateId}.docx`);
  },

  async getGeneratedLetters(documentType?: string) {
    const q = documentType && documentType !== 'ALL' ? `?document_type=${documentType}` : '';
    return request<any[]>(`/hr/letters${q}`);
  },

  async createOfferLetterDraft(payload: {
    document_type: string;
    employee_id?: string;
    candidate_id?: number;
    designation?: string;
    department?: string;
    joining_date?: string;
    internship_duration?: string;
    authorized_signatory?: string;
  }) {
    return request<any>('/hr/letters/offer', { method: 'POST', body: JSON.stringify(payload) });
  },

  async createExitLetterDraft(payload: {
    document_type: 'EXPERIENCE_LETTER' | 'RELIEVING_LETTER';
    employee_id: string;
    last_working_date: string;
    exit_verified: boolean;
    authorized_signatory?: string;
  }) {
    return request<any>('/hr/letters/exit-letter', { method: 'POST', body: JSON.stringify(payload) });
  },

  async createLorDraft(payload: {
    employee_id: string;
    referee_name: string;
    referee_approved: boolean;
    recommendation_text: string;
    authorized_signatory?: string;
  }) {
    return request<any>('/hr/letters/lor', { method: 'POST', body: JSON.stringify(payload) });
  },

  async createEmploymentLetterDraft(payload: {
    document_type: 'APPOINTMENT_LETTER' | 'PROBATION_LETTER' | 'CONFIRMATION_LETTER';
    employee_id: string;
    authorized_signatory?: string;
  }) {
    return request<any>('/hr/letters/employment-letter', { method: 'POST', body: JSON.stringify(payload) });
  },

  async approveAndIssueLetter(letterId: number, payload: { authorized_signatory?: string; remarks?: string } = {}) {
    return request<any>(`/hr/letters/${letterId}/approve-issue`, { method: 'POST', body: JSON.stringify(payload) });
  },

  async revokeLetter(letterId: number, remarks?: string) {
    return request<any>(`/hr/letters/${letterId}/revoke`, { method: 'POST', body: JSON.stringify({ remarks }) });
  },

  async deleteLetter(letterId: number) {
    return request<{ message: string; id: number }>(`/hr/letters/${letterId}`, { method: 'DELETE' });
  },

  async downloadHrLetter(letterId: number, filename?: string) {
    return this.downloadFile(`${BASE_URL}/hr/letters/${letterId}/download`, filename || `letter_${letterId}.docx`);
  },

  async previewHrLetter(letterId: number) {
    return request<any>(`/hr/letters/${letterId}/preview`);
  },

  async downloadHrLetterDraftPreview(letterId: number, filename?: string) {
    return this.downloadFile(`${BASE_URL}/hr/letters/${letterId}/preview-docx`, filename || `DRAFT_${letterId}.docx`);
  },

  async getLetterCatalog() {
    return request<{ letter_types: { code: string; label: string }[]; template_types: { code: string; label: string }[] }>('/hr/letters/catalog');
  },

  async getAuthoritySignatures() {
    return request<{ id: string; signatory_name: string; signatory_designation: string; original_filename: string }[]>('/hr/letters/signatures');
  },

  async uploadAuthoritySignature(formData: FormData) {
    return request<any>('/hr/letters/signatures', { method: 'POST', body: formData });
  },

  async prefillLetterFields(documentType: string, employeeId?: string, candidateId?: number) {
    const q = new URLSearchParams({ document_type: documentType });
    if (employeeId) q.append('employee_id', employeeId);
    if (candidateId) q.append('candidate_id', String(candidateId));
    return request<{ document_type: string; label: string; fields: { key: string; label: string; value: string; auto_filled: boolean }[] }>(`/hr/letters/prefill?${q.toString()}`);
  },

  async generateUnifiedLetterDraft(payload: {
    document_type: string;
    employee_id?: string;
    candidate_id?: number;
    template_id?: number;
    signature_id?: string;
    fields: Record<string, string>;
    remarks?: string;
  }) {
    return request<any>('/hr/letters/generate-draft', { method: 'POST', body: JSON.stringify(payload) });
  },

  async getMyLetters() {
    return request<any[]>('/me/letters');
  },

  async downloadMyLetter(letterId: number, filename?: string) {
    return this.downloadFile(`${BASE_URL}/me/letters/${letterId}/download`, filename || `letter_${letterId}.docx`);
  },

  // Portal Attendance
  async getPortalInfo(token: string) {
    return request<any>(`/attendance/portal/${token}`);
  },

  async portalCheckIn(token: string, dayType: string = 'FULL_DAY') {
    return request<any>(`/attendance/portal/${token}/check-in`, {
      method: 'POST',
      body: JSON.stringify({ day_type: dayType }),
    });
  },

  async portalCheckOut(token: string) {
    return request<any>(`/attendance/portal/${token}/check-out`, {
      method: 'POST',
      body: JSON.stringify({}),
    });
  },

  async portalSubmitLeave(token: string, formData: FormData) {
    return request<any>(`/leaves/portal/${token}/submit`, {
      method: 'POST',
      body: formData,
    });
  },

  // Admin Attendance
  async getAttendanceRecords(params: Record<string, any>) {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') {
        query.append(k, String(v));
      }
    });
    return request<any>(`/attendance/records?${query.toString()}`);
  },

  async correctRecord(recordId: number, data: any) {
    return request<any>(`/attendance/records/${recordId}/correct`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  async addManualAttendance(data: any) {
    return request<any>('/attendance/records/manual-add', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  // Employees
  async getEmployees(department?: string, statusFilter?: string) {
    const q = new URLSearchParams();
    if (department) q.append('department', department);
    if (statusFilter) q.append('status_filter', statusFilter);
    return request<any[]>(`/employees?${q.toString()}`);
  },

  async createEmployee(data: any) {
    return request<any>('/employees', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  async updateEmployee(employeeId: string, data: any) {
    return request<any>(`/employees/${employeeId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
  },

  async toggleEmployeeStatus(employeeId: string) {
    return request<any>(`/employees/${employeeId}/toggle-status`, {
      method: 'POST',
    });
  },

  async regenerateEmployeeToken(employeeId: string) {
    return request<any>(`/employees/${employeeId}/regenerate-token`, {
      method: 'POST',
    });
  },

  async getEmployeePortalLink(employeeId: string) {
    return request<{ employee_id: string; token_secret: string; portal_url?: string }>(`/employees/${employeeId}/portal-link`);
  },

  async getEmployeeDashboard(employeeId: string, startDate?: string, endDate?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    return request<any>(`/employees/${employeeId}/dashboard?${q.toString()}`);
  },

  // Departments
  async getDepartments() {
    return request<{ id: number; name: string }[]>('/departments');
  },

  async createDepartment(name: string) {
    return request<{ id: number; name: string }>('/departments', {
      method: 'POST',
      body: JSON.stringify({ name }),
    });
  },

  async updateDepartment(departmentId: number | string, name: string) {
    try {
      return await request<{ id: number; name: string }>(`/departments/${departmentId}`, {
        method: 'PUT',
        body: JSON.stringify({ name }),
      });
    } catch (err: any) {
      if (err.message && (err.message.includes('Not Found') || err.message.includes('404') || err.message.includes('Method Not Allowed') || err.message.includes('405'))) {
        return await request<{ id: number; name: string }>(`/departments/${departmentId}/update`, {
          method: 'POST',
          body: JSON.stringify({ name }),
        });
      }
      throw err;
    }
  },

  async deleteDepartment(departmentId: number | string) {
    try {
      return await request<{ message: string; id: number }>(`/departments/${departmentId}`, {
        method: 'DELETE',
      });
    } catch (err: any) {
      // Fallback for environments or proxies where DELETE is not routed or blocked
      if (err.message && (err.message.includes('Not Found') || err.message.includes('404') || err.message.includes('Method Not Allowed') || err.message.includes('405'))) {
        return await request<{ message: string; id: number }>(`/departments/${departmentId}/delete`, {
          method: 'POST',
        });
      }
      throw err;
    }
  },

  // Leaves
  async getLeaves(params: Record<string, any> = {}) {
    const q = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== null && v !== '') q.append(k, String(v));
    });
    return request<any[]>(`/leaves?${q.toString()}`);
  },

  async processLeaveDecision(requestId: number, data: { status: string; decision_remarks?: string; rejection_reason?: string }) {
    return request<any>(`/leaves/${requestId}/decision`, {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  // Analytics
  async getKPIs(startDate?: string, endDate?: string, department?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    if (department) q.append('department', department);
    return request<any>(`/analytics/kpis?${q.toString()}`);
  },

  async getDistribution(targetDate?: string, department?: string) {
    const q = new URLSearchParams();
    if (targetDate) q.append('target_date', targetDate);
    if (department) q.append('department', department);
    return request<any[]>(`/analytics/distribution?${q.toString()}`);
  },

  async getTrends(startDate?: string, endDate?: string, interval: string = 'daily', department?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    if (interval) q.append('interval', interval);
    if (department) q.append('department', department);
    return request<any[]>(`/analytics/trends?${q.toString()}`);
  },

  async getDepartmentAnalytics(startDate?: string, endDate?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    return request<any[]>(`/analytics/departments?${q.toString()}`);
  },

  async getLeaveAnalytics(startDate?: string, endDate?: string, department?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    if (department) q.append('department', department);
    return request<any[]>(`/analytics/leaves?${q.toString()}`);
  },

  async getEmployeeRanking(startDate?: string, endDate?: string, department?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    if (department) q.append('department', department);
    return request<any[]>(`/analytics/ranking?${q.toString()}`);
  },

  async getExceptions() {
    return request<any>('/analytics/exceptions');
  },

  async getAuditLogs(limit: number = 50) {
    return request<any[]>(`/analytics/audit-logs?limit=${limit}`);
  },

  async getSchedules() {
    return request<any[]>('/schedules');
  },

  async getHolidays() {
    return request<any[]>('/schedules/holidays');
  },

  async addHoliday(data: { holiday_date: string; description: string; holiday_type?: string }) {
    return request<any>('/schedules/holidays', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  async deleteHoliday(holidayId: number) {
    return request<any>(`/schedules/holidays/${holidayId}`, {
      method: 'DELETE',
    });
  },

  // Export URLs & Secure Download Helpers (Authentication via Bearer token in headers, no URL query tokens)
  getCompanyExcelUrl(startDate?: string, endDate?: string, department?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    if (department) q.append('department', department);
    return `${BASE_URL}/reports/company/excel?${q.toString()}`;
  },

  getCompanyCsvUrl(startDate?: string, endDate?: string, department?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    if (department) q.append('department', department);
    return `${BASE_URL}/reports/company/csv?${q.toString()}`;
  },

  getEmployeeExcelUrl(employeeId: string, startDate?: string, endDate?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    return `${BASE_URL}/reports/employee/${employeeId}/excel?${q.toString()}`;
  },

  getEmployeeCsvUrl(employeeId: string, startDate?: string, endDate?: string) {
    const q = new URLSearchParams();
    if (startDate) q.append('start_date', startDate);
    if (endDate) q.append('end_date', endDate);
    return `${BASE_URL}/reports/employee/${employeeId}/csv?${q.toString()}`;
  },

  async downloadFile(url: string, fallbackFilename?: string) {
    const token = getAuthToken();
    const headers: HeadersInit = token ? { Authorization: `Bearer ${token}` } : {};
    const res = await fetch(url, { headers });
    if (!res.ok) {
      let msg = 'Download failed';
      try {
        const data = await res.json();
        msg = data.detail || msg;
      } catch {
        msg = res.statusText || msg;
      }
      throw new Error(msg);
    }
    const blob = await res.blob();
    const disposition = res.headers.get('Content-Disposition');
    let filename = fallbackFilename || 'download';
    if (disposition && disposition.includes('filename=')) {
      const match = disposition.match(/filename="?([^";]+)"?/);
      if (match && match[1]) filename = match[1];
    }
    const blobUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = blobUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
  },

  async downloadAttachment(attachmentId: number, fallbackFilename?: string) {
    return this.downloadFile(`${BASE_URL}/attachments/${attachmentId}/download`, fallbackFilename);
  },

  // Phase 10: Assets & Exit Management
  async getAssets(statusFilter?: string) {
    const q = statusFilter && statusFilter !== 'ALL' ? `?status_filter=${statusFilter}` : '';
    return request<any[]>(`/hr/assets${q}`);
  },

  async createAsset(payload: { asset_tag: string; category: string; brand_model: string; serial_number?: string; notes?: string }) {
    return request<any>('/hr/assets', { method: 'POST', body: JSON.stringify(payload) });
  },

  async assignAsset(assetId: number, payload: { employee_id: string; condition_on_issue?: string }) {
    return request<any>(`/hr/assets/${assetId}/assign`, { method: 'POST', body: JSON.stringify(payload) });
  },

  async returnAsset(assetId: number, payload: { condition_on_return?: string; next_status?: string } = {}) {
    return request<any>(`/hr/assets/${assetId}/return`, { method: 'POST', body: JSON.stringify(payload) });
  },

  async getExitCases(statusFilter?: string) {
    const q = statusFilter && statusFilter !== 'ALL' ? `?status_filter=${statusFilter}` : '';
    return request<any[]>(`/hr/exits${q}`);
  },

  async initiateExit(payload: { employee_id: string; resignation_date: string; last_working_date: string; reason: string; remarks?: string }) {
    return request<any>('/hr/exits', { method: 'POST', body: JSON.stringify(payload) });
  },

  async updateExitClearance(exitId: number, payload: { it_access_revoked?: boolean; knowledge_transfer_done?: boolean; hr_exit_interview_done?: boolean; remarks?: string }) {
    return request<any>(`/hr/exits/${exitId}/clearance`, { method: 'PATCH', body: JSON.stringify(payload) });
  },

  async completeExit(exitId: number) {
    return request<any>(`/hr/exits/${exitId}/complete`, { method: 'POST' });
  },

  // Phase 12: In-App Notifications
  async getNotifications() {
    return request<{ unread_count: number; items: any[] }>('/notifications');
  },

  async markNotificationRead(id: number) {
    return request<{ message: string; id: number }>(`/notifications/${id}/read`, { method: 'POST' });
  },

  async markAllNotificationsRead() {
    return request<{ message: string; updated_count: number }>('/notifications/read-all', { method: 'POST' });
  },

  async remindIncompleteProfiles() {
    return request<{ message: string; sent_count: number; employee_ids: string[] }>('/notifications/remind-incomplete', {
      method: 'POST',
    });
  },

  async sendNotification(payload: { target_mode: 'SINGLE' | 'ALL'; employee_id?: string; title: string; message: string }) {
    return request<{ message: string; target_mode: string; sent_count: number; employee_ids: string[] }>('/notifications/send', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  // HR Profile & Document Compliance Tracker
  async getHrComplianceTracker() {
    return request<{ summary: any; employees: any[] }>('/hr/compliance-tracker');
  },

  async verifyHrDocument(docId: number, status: 'VERIFIED' | 'REJECTED', remarks?: string) {
    return request<any>(`/hr/documents/${docId}/verify`, {
      method: 'POST',
      body: JSON.stringify({ status, remarks }),
    });
  },

  async downloadHrDocument(docId: number, filename?: string) {
    return this.downloadFile(`${BASE_URL}/hr/documents/${docId}/download`, filename || `document_${docId}`);
  },

  // Document Management & PDF Automation (/api/documents/*)
  async getDocumentFieldCatalog() {
    return request<{
      field_types: string[];
      data_sources: string[];
      employee_db_fields: { key: string; label: string }[];
      company_setting_fields: { key: string; label: string }[];
    }>('/documents/field-catalog');
  },

  async getDocumentCategories(includeInactive: boolean = false) {
    return request<any[]>(`/documents/categories?include_inactive=${includeInactive}`);
  },

  async createDocumentCategory(payload: { name: string; code?: string; description?: string }) {
    return request<any>('/documents/categories', { method: 'POST', body: JSON.stringify(payload) });
  },

  async updateDocumentCategory(catId: number, payload: { name?: string; description?: string; is_active?: boolean }) {
    return request<any>(`/documents/categories/${catId}`, { method: 'PUT', body: JSON.stringify(payload) });
  },

  async getDocumentSettings() {
    return request<any>('/documents/settings');
  },

  async updateDocumentSettings(payload: {
    company_name: string;
    company_address: string;
    company_email: string;
    company_phone: string;
    company_website: string;
    default_signatory_name: string;
    default_signatory_designation: string;
    document_number_prefix: string;
  }) {
    return request<any>('/documents/settings', { method: 'PUT', body: JSON.stringify(payload) });
  },

  async getDocTemplates(params?: { category_id?: number; active_only?: boolean }) {
    const q = new URLSearchParams();
    if (params?.category_id) q.append('category_id', String(params.category_id));
    if (params?.active_only) q.append('active_only', 'true');
    const qs = q.toString();
    return request<any[]>(`/documents/templates${qs ? `?${qs}` : ''}`);
  },

  async uploadDocTemplate(formData: FormData) {
    return request<any>('/documents/templates', { method: 'POST', body: formData });
  },

  async getDocTemplateDetail(templateId: number) {
    return request<any>(`/documents/templates/${templateId}`);
  },

  async updateDocTemplate(templateId: number, payload: { name?: string; description?: string; category_id?: number; is_active?: boolean }) {
    return request<any>(`/documents/templates/${templateId}`, { method: 'PUT', body: JSON.stringify(payload) });
  },

  async archiveDocTemplate(templateId: number) {
    return request<any>(`/documents/templates/${templateId}`, { method: 'DELETE' });
  },

  async getDocTemplateFields(templateId: number) {
    return request<any[]>(`/documents/templates/${templateId}/fields`);
  },

  async updateDocTemplateFields(templateId: number, fields: any[]) {
    return request<any[]>(`/documents/templates/${templateId}/fields`, {
      method: 'PUT',
      body: JSON.stringify({ fields }),
    });
  },

  async testDocTemplate(templateId: number, sampleValues: Record<string, any> = {}) {
    return request<any>(`/documents/templates/${templateId}/test`, {
      method: 'POST',
      body: JSON.stringify({ sample_values: sampleValues }),
    });
  },

  async prefillDocumentGeneration(templateId: number, employeeId: string) {
    return request<any>(`/documents/prefill?template_id=${templateId}&employee_id=${encodeURIComponent(employeeId)}`);
  },

  async previewDocumentGeneration(payload: { employee_id: string; template_id: number; field_values: Record<string, any> }) {
    return request<any>('/documents/preview', { method: 'POST', body: JSON.stringify(payload) });
  },

  async generateDocumentPdf(payload: {
    employee_id: string;
    template_id: number;
    field_values: Record<string, any>;
    remarks?: string;
    idempotency_key?: string;
  }) {
    return request<any>('/documents/generate', { method: 'POST', body: JSON.stringify(payload) });
  },

  async getDocumentJobStatus(docId: number) {
    return request<any>(`/documents/${docId}/status`);
  },

  async retryDocumentJob(docId: number) {
    return request<any>(`/documents/${docId}/retry`, { method: 'POST' });
  },

  async reissueDocument(docId: number) {
    return request<any>(`/documents/${docId}/reissue`, { method: 'POST' });
  },

  async getDocumentsHistory(params?: { search?: string; document_type?: string; status_filter?: string; date_from?: string; date_to?: string }) {
    const q = new URLSearchParams();
    if (params?.search) q.append('search', params.search);
    if (params?.document_type && params.document_type !== 'ALL') q.append('document_type', params.document_type);
    if (params?.status_filter && params.status_filter !== 'ALL') q.append('status_filter', params.status_filter);
    if (params?.date_from) q.append('date_from', params.date_from);
    if (params?.date_to) q.append('date_to', params.date_to);
    const qs = q.toString();
    return request<any[]>(`/documents${qs ? `?${qs}` : ''}`);
  },

  async downloadAutomatedDocument(docId: number, format: 'pdf' | 'docx' = 'pdf', filename?: string) {
    return this.downloadFile(
      `${BASE_URL}/documents/${docId}/download?format=${format}`,
      filename || `document_${docId}.${format}`
    );
  },
};
