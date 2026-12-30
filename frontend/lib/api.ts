import type {
  CRMContact,
  Conversation,
  KnowledgeCrawlPayload,
  KnowledgeCrawlResult,
  KnowledgeItem,
  KnowledgePayload,
  KnowledgeUploadResult,
  Message,
  ConversationMode,
  Product,
  ProductPayload,
  SendMessagePayload,
  TenantSession,
  PipelineStage,
  PipelineStagePayload,
  BotRule,
  BotRulePayload,
  FlowGraphPayload,
  FlowNodePayload,
  FlowEdgePayload,
  FlowItem,
  FlowPayload,
  FlowVersionItem,
  FlowAnalytics,
  SystemSettings,
  SystemSettingsPayload,
  DeleteFlowResponse,
  WhatsAppProvider,
  WhatsAppTemplate,
  WhatsAppCampaign,
  WhatsAppCampaignRecipient,
  AccountMe,
  AccountProfile,
  AccountPreferences,
  AccountSecurity,
  AuditLog,
  WorkspaceUser,
  TaskItem,
  TaskUpdatePayload,
  GoogleCalendarConnectionStatus, BillingPlan, CurrentBillingState, TrialBillingState
} from './types';

export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "https://api.wazzaapi.com.br").replace(/\/$/, "");
const TENANT_STORAGE_KEY = 'tenant';
const TOKEN_STORAGE_KEY = 'token';
const TENANT_ID_STORAGE_KEY = 'tenant_id';

function getTenantFromSubdomain(hostname: string): string | null {
  const normalized = hostname.split(':')[0].trim().toLowerCase();
  if (!normalized) return null;
  const parts = normalized.split('.');
  if (parts.length < 3) return null;

  const subdomain = parts[0]?.trim();
  if (!subdomain || subdomain === 'www') return null;
  return subdomain;
}

export function getTenantSlugOrId(): string | null {
  if (typeof window === 'undefined') return null;

  const storedTenant = localStorage.getItem(TENANT_STORAGE_KEY);
  if (storedTenant) {
    try {
      const parsed = JSON.parse(storedTenant) as Partial<TenantSession>;
      if (parsed.slug) return parsed.slug;
      if (parsed.tenant_id) return parsed.tenant_id;
    } catch {
      if (storedTenant.trim()) return storedTenant.trim();
    }
  }

  return localStorage.getItem(TENANT_ID_STORAGE_KEY) || getTenantFromSubdomain(window.location.hostname);
}

export function getTenant(): string | null {
  if (typeof window === 'undefined') return null;

  const tenantId = localStorage.getItem(TENANT_ID_STORAGE_KEY);
  if (tenantId) return tenantId;

  const storedTenant = localStorage.getItem(TENANT_STORAGE_KEY);
  if (storedTenant) {
    try {
      const parsed = JSON.parse(storedTenant) as Partial<TenantSession>;
      if (parsed.tenant_id) return parsed.tenant_id;
      if (parsed.slug) return parsed.slug;
    } catch {
      if (storedTenant.trim()) return storedTenant.trim();
    }
  }

  return getTenantFromSubdomain(window.location.hostname);
}

function buildApiUrl(path: string) {
  if (/^https?:\/\//.test(path)) return path;
  return `${API_URL}${path.startsWith('/') ? path : `/${path}`}`;
}

function clearAuthSession() {
  if (typeof window === 'undefined') return;

  localStorage.removeItem(TENANT_STORAGE_KEY);
  localStorage.removeItem(TOKEN_STORAGE_KEY);
  localStorage.removeItem(TENANT_ID_STORAGE_KEY);
}

export function getTenantSessionFromStorage(): TenantSession | null {
  if (typeof window === 'undefined') return null;

  const token = localStorage.getItem(TOKEN_STORAGE_KEY);
  const tenantId = localStorage.getItem(TENANT_ID_STORAGE_KEY);
  const saved = localStorage.getItem(TENANT_STORAGE_KEY);

  if (!token || !tenantId) return null;

  if (!saved) {
    return { token, tenant_id: tenantId };
  }

  try {
    const parsed = JSON.parse(saved) as Partial<TenantSession>;
    return {
      token,
      tenant_id: tenantId,
      slug: parsed.slug
    };
  } catch {
    localStorage.removeItem(TENANT_STORAGE_KEY);
    return { token, tenant_id: tenantId };
  }
}

/**
 * Wrapper padrão para requisições HTTP no frontend.
 *
 * Mantém a injeção automática de `Content-Type` (quando aplicável) e `X-Tenant-ID`
 * para rotas protegidas. Rotas de flow (`/api/flows*`) devem usar somente este
 * wrapper para garantir consistência de autenticação e tenancy.
 */
export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const isBrowser = typeof window !== 'undefined';
  const headers = new Headers(init.headers);
  const hasBody = typeof init.body !== 'undefined' && init.body !== null;

  if (hasBody && !headers.has('Content-Type') && !(init.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json');
  }

  const resolvedPath = (() => {
    if (!/^https?:\/\//.test(path)) return path;

    try {
      return new URL(path).pathname;
    } catch {
      return path;
    }
  })();

  if (isBrowser) {
    const token = localStorage.getItem(TOKEN_STORAGE_KEY);
    const tenantId = getTenant();

    if (token && !headers.has('Authorization')) {
      headers.set('Authorization', `Bearer ${token}`);
    }

    const isProtectedApiRoute =
      resolvedPath.startsWith('/api') && !resolvedPath.startsWith('/api/login') && !resolvedPath.startsWith('/api/register');

    if (tenantId && isProtectedApiRoute && !headers.has('X-Tenant-ID')) {
      headers.set('X-Tenant-ID', tenantId);
    } else if (isProtectedApiRoute && resolvedPath.startsWith('/api/flows')) {
      throw new Error('Tenant não encontrado para requisições de flow.');
    }
  }

  const url = buildApiUrl(path);
  console.log('API CALL →', url);

  const response = await fetch(url, {
    ...init,
    headers
  });

  if (response.status === 401 && isBrowser) {
    clearAuthSession();
    window.location.href = '/login';
  }

  return response;
}

export class ApiResponseError extends Error {
  constructor(
    public readonly status: number,
    public readonly errorCode: string | null,
    public readonly responseBody: unknown,
  ) {
    super(`HTTP ${status}${errorCode ? `: ${errorCode}` : ''}`);
    this.name = 'ApiResponseError';
  }
}

export async function parseApiResponse<T>(res: Response): Promise<T> {
  const body = await res.text();

  if (!res.ok) {
    let payload: unknown = body;
    let errorCode: string | null = null;
    try {
      payload = JSON.parse(body) as unknown;
      if (payload && typeof payload === 'object') {
        const detail = (payload as Record<string, unknown>).detail;
        if (typeof detail === 'string') errorCode = detail;
        else if (detail && typeof detail === 'object' && typeof (detail as Record<string, unknown>).code === 'string') {
          errorCode = (detail as Record<string, unknown>).code as string;
        }
      }
    } catch {
      // Keep non-JSON response text for development diagnostics.
    }
    throw new ApiResponseError(res.status, errorCode, payload);
  }

  if (res.status === 204 || res.status === 205 || body.trim().length === 0) {
    return undefined as T;
  }

  return JSON.parse(body) as T;
}

/** Downloads a portable, server-sanitized definition of the current Flow. */
export async function exportFlow(flowId: string): Promise<string> {
  const response = await apiFetch(`/api/flows/${encodeURIComponent(flowId)}/export`, {
    method: 'GET',
    headers: { Accept: 'application/json' },
  });
  if (!response.ok) {
    const body = await response.text();
    throw new Error(`HTTP ${response.status}: ${body}`);
  }

  const disposition = response.headers.get('Content-Disposition') || '';
  const filename = disposition.match(/filename="([^"]+)"/i)?.[1] || 'fluxo.wazza-flow.json';
  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.style.display = 'none';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(objectUrl);
  return filename;
}

export type MarketplaceTemplatePublishPayload = {
  name: string;
  description: string;
  category: string;
  modality: string;
  tags: string[];
  version: string;
  template_kind: 'flow' | 'appointment_assistant';
  assistant_mapping?: {
    clinic_name_node_id: string;
    clinic_name_field: 'data.content';
    services_node_id: string;
    calendar_node_ids: string[];
    handoff_node_ids: string[];
  };
};

export type MarketplaceTemplateVersion = {
  id: string;
  template_id: string;
  slug: string;
  name: string;
  version: string;
  status: string;
};

export type MarketplaceCatalogItem = {
  source: 'legacy' | 'official';
  key: string;
  template_id?: string;
  version_id?: string;
  slug: string;
  name: string;
  description: string | null;
  category: string;
  segment: string;
  modality: string;
  version: string;
  status: 'published';
  template_type: 'flow_template' | 'ai_composition' | 'business_kit' | 'official_flow';
  capabilities: string[];
  commercial: {
    availability: 'installable_real' | 'preview_only';
    estimated_time?: string | null;
    level?: string | null;
    tags?: string[];
  };
};

export async function getMarketplaceCatalog(): Promise<MarketplaceCatalogItem[]> {
  const payload = await parseApiResponse<unknown>(await apiFetch('/api/marketplace/catalog'));
  if (!Array.isArray(payload)) throw new Error('invalid_marketplace_catalog');
  return payload.filter((value): value is MarketplaceCatalogItem => {
    if (!value || typeof value !== 'object') return false;
    const item = value as Record<string, unknown>;
    const commercial = item.commercial;
    const hasOfficialIdentity = item.source !== 'official'
      || (typeof item.template_id === 'string' && typeof item.version_id === 'string');
    return (item.source === 'legacy' || item.source === 'official') && hasOfficialIdentity
      && typeof item.key === 'string' && typeof item.slug === 'string'
      && typeof item.name === 'string' && (typeof item.description === 'string' || item.description === null)
      && typeof item.category === 'string' && typeof item.segment === 'string'
      && typeof item.modality === 'string' && typeof item.version === 'string'
      && item.status === 'published' && Array.isArray(item.capabilities)
      && item.capabilities.every((entry) => typeof entry === 'string')
      && !!commercial && typeof commercial === 'object'
      && ['installable_real', 'preview_only'].includes(String((commercial as Record<string, unknown>).availability));
  });
}

export type OfficialTemplateInstallation = {
  installation_id: string;
  flow_id: string;
  flow_version_id: string;
  template_version_id: string;
  post_install_route: string;
};

export async function installOfficialMarketplaceTemplate(slug: string, versionId: string): Promise<OfficialTemplateInstallation> {
  const response = await apiFetch(`/api/marketplace/official-templates/${encodeURIComponent(slug)}/install`, {
    method: 'POST', body: JSON.stringify({ version_id: versionId }),
  });
  return parseApiResponse<OfficialTemplateInstallation>(response);
}

/** Publishes the current saved FlowVersion snapshot to the Marketplace. */
export async function publishFlowAsMarketplaceTemplate(
  flowId: string,
  payload: MarketplaceTemplatePublishPayload,
): Promise<MarketplaceTemplateVersion> {
  const response = await apiFetch(`/api/marketplace/official-templates/from-flow/${flowId}`, {
    method: 'POST',
    body: JSON.stringify({
      ...payload,
      segment: 'Geral',
      level: payload.modality === 'Sem IA' ? 'Determinístico' : payload.modality,
      estimated_time: '5 min',
      status: 'published',
    }),
  });
  return parseApiResponse<MarketplaceTemplateVersion>(response);
}

export type AppointmentAssistantStatus =
  | 'needs_configuration' | 'ready_to_activate' | 'active' | 'changes_pending'
  | 'customized' | 'integration_error' | 'configuration_error';
export type AppointmentCalendarStatus = 'connected' | 'inactive' | 'missing' | 'not_configured';
export type AppointmentNoticeCode =
  | 'assistant_configuration_required' | 'assistant_flow_customized'
  | 'assistant_calendar_connection_required' | 'assistant_calendar_connection_inactive'
  | 'assistant_management_unknown' | 'assistant_management_inconsistent'
  | 'assistant_activation_required' | 'assistant_appointment_policy_invalid';

export type AppointmentServiceConfiguration = { id: string; label: string; duration_minutes: number };
export type AppointmentHandoffConfiguration = { enabled: boolean; reason: string | null };
export type AppointmentAssistantConfiguration = {
  schema_version: 1;
  clinic_name: string;
  services: AppointmentServiceConfiguration[];
  google_calendar_connection_id: string | null;
  calendar: { provider: 'wazza_native' | 'google_calendar'; timezone?: string | null; business_hours?: Record<string, Array<{ start: string; end: string }>> | null; resource_name?: string | null };
  handoff: AppointmentHandoffConfiguration;
};
export type AppointmentConfigurator = {
  installation_id: string;
  assistant: { type: 'appointment'; template_id: string; template_version_id: string | null; flow_id: string | null; flow_name: string | null; status: AppointmentAssistantStatus };
  configuration: { status: 'configured' | 'needs_configuration'; version: number; clinic_name: string | null; services: AppointmentServiceConfiguration[]; handoff: AppointmentHandoffConfiguration | null };
  calendar: { connection_id: string | null; status: AppointmentCalendarStatus; provider: 'wazza_native' | 'google_calendar'; binding_id: string | null; native_calendar_id: string | null; native_resource_id: string | null; available_connections: Array<{ id: string; status: 'active'; label: string }> };
  scheduling: { scope: 'workspace'; timezone: string; business_hours: Record<string, Array<{ start: string; end: string }>>; slot_interval_minutes: number; default_duration_minutes: number } | null;
  management: { mode: 'managed' | 'customized' | 'unknown' | 'inconsistent'; has_drift: boolean | null };
  activation: { active: boolean; up_to_date: boolean; needs_activation: boolean; would_replace_active_flow: boolean };
  actions: { can_edit: boolean; can_activate: boolean; can_open_builder: boolean };
  concurrency: { configuration_version: number; managed_flow_version_id: string | null };
  notices: Array<{ code: AppointmentNoticeCode; severity: 'info' | 'warning' | 'error' }>;
};
export type AppointmentConfigurationUpdate = { expected_configuration_version: number; configuration: AppointmentAssistantConfiguration };
export type AppointmentActivationRequest = { expected_configuration_version: number; expected_managed_flow_version_id: string | null; confirm_replace_active_flow: boolean };

export class AppointmentAssistantApiError extends Error {
  constructor(public readonly status: number, public readonly code: string, message = 'Não foi possível concluir a operação.') {
    super(message);
    this.name = 'AppointmentAssistantApiError';
  }
}

async function appointmentResponse<T>(response: Response): Promise<T> {
  const text = await response.text();
  if (response.ok) return JSON.parse(text) as T;
  let code = `http_${response.status}`;
  try {
    const value = JSON.parse(text) as { detail?: string | { code?: string }; error?: { code?: string } };
    code = (typeof value.detail === 'string' ? value.detail : value.detail?.code) || value.error?.code || code;
  } catch { /* Keep the safe HTTP code; never expose an arbitrary response body. */ }
  throw new AppointmentAssistantApiError(response.status, code);
}

export async function getAppointmentConfigurator(installationId: string): Promise<AppointmentConfigurator> {
  return appointmentResponse(await apiFetch(`/api/marketplace/installations/${encodeURIComponent(installationId)}/configurator`));
}
export async function updateAppointmentConfiguration(installationId: string, payload: AppointmentConfigurationUpdate): Promise<void> {
  await appointmentResponse(await apiFetch(`/api/marketplace/installations/${encodeURIComponent(installationId)}/configuration`, { method: 'PUT', body: JSON.stringify(payload) }));
}
export async function activateAppointmentAssistant(installationId: string, payload: AppointmentActivationRequest): Promise<void> {
  await appointmentResponse(await apiFetch(`/api/marketplace/installations/${encodeURIComponent(installationId)}/activate`, { method: 'POST', body: JSON.stringify(payload) }));
}

export async function getCurrentBilling(): Promise<CurrentBillingState> { return parseApiResponse<CurrentBillingState>(await apiFetch('/api/billing/current')); }
export async function getTrialBilling(): Promise<TrialBillingState> { return parseApiResponse<TrialBillingState>(await apiFetch('/api/billing/trial')); }
export async function listBillingPlans(): Promise<BillingPlan[]> { return parseApiResponse<BillingPlan[]>(await apiFetch('/api/billing/plans')); }
export async function createBillingCheckout(plan_code: string, billing_interval: "monthly" | "annual"): Promise<{ checkout_url: string }> { return parseApiResponse(await apiFetch('/api/billing/checkout', { method: 'POST', body: JSON.stringify({ plan_code, billing_interval, success_path: '/dashboard/settings?section=billing&checkout=success', cancel_path: '/dashboard/settings?section=billing&checkout=cancel' }) })); }
export async function openBillingPortal(): Promise<{ portal_url: string }> { return parseApiResponse(await apiFetch('/api/billing/portal', { method: 'POST' })); }

export type RegisterApiErrorCode =
  | 'PHONE_ALREADY_REGISTERED' | 'EMAIL_ALREADY_REGISTERED' | 'WORKSPACE_ALREADY_EXISTS'
  | 'SLUG_ALREADY_EXISTS' | 'INVALID_PASSWORD' | 'INVALID_EMAIL' | 'INVALID_PHONE'
  | 'INVALID_WORKSPACE_NAME' | 'TURNSTILE_FAILED' | 'RATE_LIMIT' | 'TRIAL_UNAVAILABLE'
  | 'INTERNAL_ERROR' | 'VALIDATION_ERROR';

export class RegisterApiError extends Error {
  constructor(public readonly code: RegisterApiErrorCode, public readonly field?: string, message = 'Não foi possível concluir seu cadastro.') {
    super(message);
    this.name = 'RegisterApiError';
  }
}

export async function checkRegistrationAvailability(field: 'email' | 'phone' | 'workspace', value: string): Promise<boolean> {
  const params = new URLSearchParams({ field, value });
  const response = await apiFetch(`/api/register/availability?${params.toString()}`);
  const body = await parseApiResponse<{ success: boolean; available: boolean }>(response);
  return body.available;
}

export async function registerTenant(payload: Record<string, string>, turnstileToken: string): Promise<TenantSession> {
  const requestPayload = { ...payload, turnstile_token: turnstileToken };
  const sanitizedPayload = {
    ...requestPayload,
    password: payload.password ? '***' : payload.password,
    confirm_password: payload.confirm_password ? '***' : payload.confirm_password,
    turnstile_token: turnstileToken ? '***' : turnstileToken
  };
  console.log('[REGISTER REQUEST]', sanitizedPayload);

  const res = await apiFetch('/api/register', {
    method: 'POST',
    body: JSON.stringify(requestPayload)
  });

  if (res.ok) return parseApiResponse<TenantSession>(res);

  try {
    const body = await res.json() as { error?: { code?: RegisterApiErrorCode; field?: string; message?: string } };
    if (body.error?.code) throw new RegisterApiError(body.error.code, body.error.field, body.error.message);
  } catch (error) {
    if (error instanceof RegisterApiError) throw error;
  }
  throw new RegisterApiError('INTERNAL_ERROR', undefined, 'Não foi possível concluir seu cadastro. Tente novamente.');
}

export async function tenantLogin(email: string, password: string, turnstileToken: string, factor?: string): Promise<TenantSession> {
  const res = await apiFetch('/api/login', {
    method: 'POST',
    body: JSON.stringify({ email, password, factor, turnstile_token: turnstileToken })
  });

  return parseApiResponse<TenantSession>(res);
}


export async function resetConversation(conversationId: string): Promise<{ ok: boolean }> {
  const res = await apiFetch(`/api/admin/reset-conversation/${conversationId}`, {
    method: 'POST'
  });

  return parseApiResponse<{ ok: boolean }>(res);
}

export async function getConversations(limit?: number): Promise<Conversation[]> {
  const query = typeof limit === 'number' && Number.isFinite(limit) ? `?limit=${Math.max(1, Math.floor(limit))}` : '';
  const res = await apiFetch(`/api/conversations${query}`);
  return parseApiResponse<Conversation[]>(res);
}

export async function getMessagesByConversation(conversationId: string): Promise<Message[]> {
  const res = await apiFetch(`/api/messages/conversation/${conversationId}`);
  return parseApiResponse<Message[]>(res);
}

export async function updateConversationMode(conversationId: string, mode: ConversationMode) {
  const token = localStorage.getItem('token');
  const newMode = mode;
  console.log('TOKEN:', token);
  console.log('MODE:', newMode);
  console.log('PATCH MODE URL:', `${API_URL}/api/conversations/${conversationId}/mode?mode=${newMode}`);

  const res = await apiFetch(`/api/conversations/${conversationId}/mode?mode=${newMode}`, {
    method: 'PATCH',
    headers: {
      Authorization: `Bearer ${token}`
    }
  });

  return parseApiResponse(res);
}

export type ConversationAssignmentResponse = {
  phone: string;
  status: string;
  conversation_id?: string | null;
  mode?: string | null;
  assigned_user_id?: string | null;
  assigned_user_name?: string | null;
  conversation?: Conversation | null;
};

export async function assignConversationToSelf(conversationId: string): Promise<ConversationAssignmentResponse> {
  const res = await apiFetch(`/api/conversations/${conversationId}/assign`, {
    method: 'PATCH',
    body: JSON.stringify({ self: true })
  });
  return parseApiResponse<ConversationAssignmentResponse>(res);
}

export async function releaseConversationAssignment(conversationId: string): Promise<ConversationAssignmentResponse> {
  const res = await apiFetch(`/api/conversations/${conversationId}/assign`, {
    method: 'PATCH',
    body: JSON.stringify({ user_id: null })
  });
  return parseApiResponse<ConversationAssignmentResponse>(res);
}

export async function sendMessage(phone: string, message: string, contact_id?: string) {
  const res = await apiFetch('/api/send-message', {
    method: 'POST',
    body: JSON.stringify({ phone, message, contact_id })
  });
  return parseApiResponse(res);
}

export async function getContacts(): Promise<CRMContact[]> {
  const res = await apiFetch('/api/contacts');
  const payload = await parseApiResponse<CRMContact[] | { items?: CRMContact[]; contacts?: CRMContact[] }>(res);
  if (Array.isArray(payload)) return payload;
  if (Array.isArray(payload.items)) return payload.items;
  if (Array.isArray(payload.contacts)) return payload.contacts;
  return [];
}

export async function sendMessageToBackend(payload: SendMessagePayload) {
  const response = await apiFetch('/api/send-message', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  return parseApiResponse(response);
}

export async function getProducts(): Promise<Product[]> {
  const res = await apiFetch('/api/products');
  return parseApiResponse<Product[]>(res);
}

export async function createProduct(payload: ProductPayload): Promise<Product> {
  const res = await apiFetch('/api/products', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  return parseApiResponse<Product>(res);
}

export async function updateProduct(productId: string, payload: ProductPayload): Promise<Product> {
  const res = await apiFetch(`/api/products/${productId}`, {
    method: 'PUT',
    body: JSON.stringify(payload)
  });

  return parseApiResponse<Product>(res);
}

export async function deleteProduct(productId: string): Promise<void> {
  const res = await apiFetch(`/api/products/${productId}`, {
    method: 'DELETE'
  });

  await parseApiResponse<void>(res);
}

export async function getKnowledge(): Promise<KnowledgeItem[]> {
  const res = await apiFetch('/api/knowledge');
  return parseApiResponse<KnowledgeItem[]>(res);
}

export async function createKnowledge(payload: KnowledgePayload): Promise<KnowledgeItem> {
  const res = await apiFetch('/api/knowledge', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  return parseApiResponse<KnowledgeItem>(res);
}

export async function deleteKnowledge(knowledgeId: string): Promise<void> {
  const res = await apiFetch(`/api/knowledge/${knowledgeId}`, {
    method: 'DELETE'
  });

  await parseApiResponse<void>(res);
}

export async function uploadKnowledgePdf(file: File): Promise<KnowledgeUploadResult> {
  const formData = new FormData();
  formData.append('file', file);

  const res = await apiFetch('/api/knowledge/upload-pdf', {
    method: 'POST',
    body: formData
  });

  return parseApiResponse<KnowledgeUploadResult>(res);
}

export async function crawlKnowledgeSite(payload: KnowledgeCrawlPayload): Promise<KnowledgeCrawlResult> {
  const res = await apiFetch('/api/knowledge/crawl', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  return parseApiResponse<KnowledgeCrawlResult>(res);
}


export type DashboardActivity = {
  id: string;
  type: string;
  title: string;
  description?: string | null;
  entity_type?: string | null;
  contact_name?: string | null;
  phone?: string | null;
  entity_id?: string | null;
  created_at: string;
};

export async function getDashboardActivity(): Promise<DashboardActivity[]> {
  const res = await apiFetch('/api/dashboard/activity');
  return parseApiResponse<DashboardActivity[]>(res);
}

export async function getPipeline(): Promise<PipelineStage[]> {
  const res = await apiFetch('/api/pipeline');
  return parseApiResponse<PipelineStage[]>(res);
}

export async function listPipelineStages(): Promise<PipelineStage[]> {
  const res = await apiFetch('/api/pipeline/stages');
  return parseApiResponse<PipelineStage[]>(res);
}

export async function createPipelineStage(payload: Required<Pick<PipelineStagePayload, 'name'>> & Pick<PipelineStagePayload, 'position'>): Promise<PipelineStage> {
  const res = await apiFetch('/api/pipeline', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
  return parseApiResponse<PipelineStage>(res);
}

export async function updatePipelineStage(stageId: string, payload: PipelineStagePayload): Promise<PipelineStage> {
  const res = await apiFetch(`/api/pipeline/${stageId}`, {
    method: 'PUT',
    body: JSON.stringify(payload)
  });
  return parseApiResponse<PipelineStage>(res);
}

export async function reorderPipelineStages(stageIds: string[]): Promise<PipelineStage[]> {
  const res = await apiFetch('/api/pipeline/reorder', {
    method: 'PATCH',
    body: JSON.stringify({ stage_ids: stageIds })
  });
  return parseApiResponse<PipelineStage[]>(res);
}

export async function moveLeadToStage(leadId: string, stageId: string) {
  const normalizedStageId = stageId?.trim();
  if (!normalizedStageId) {
    throw new Error('Etapa de destino ausente para mover lead.');
  }

  const res = await apiFetch(`/api/leads/${leadId}/move`, {
    method: 'PATCH',
    body: JSON.stringify({ stage_id: normalizedStageId })
  });

  return parseApiResponse(res);
}


export async function getBotRules(): Promise<BotRule[]> {
  const res = await apiFetch('/api/bot/rules');
  return parseApiResponse<BotRule[]>(res);
}

export async function createBotRule(payload: BotRulePayload): Promise<BotRule> {
  const res = await apiFetch('/api/bot/rules', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  return parseApiResponse<BotRule>(res);
}

export async function deleteBotRule(ruleId: string): Promise<void> {
  const res = await apiFetch(`/api/bot/rules/${ruleId}`, {
    method: 'DELETE'
  });

  await parseApiResponse<void>(res);
}


export async function getFlowGraph(tenantId: string, flowId?: string): Promise<FlowGraphPayload> {
  const query = flowId ? `?flow_id=${encodeURIComponent(flowId)}` : '';
  const res = await apiFetch(`/api/flows/${tenantId}${query}`);
  return parseApiResponse<FlowGraphPayload>(res);
}

export async function saveFlowGraph(
  tenantId: string,
  payload: { nodes: FlowNodePayload[]; edges: FlowEdgePayload[] },
  flowId?: string
): Promise<FlowGraphPayload> {
  const query = flowId ? `?flow_id=${encodeURIComponent(flowId)}` : '';
  const res = await apiFetch(`/api/flows/${tenantId}${query}`, {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  return parseApiResponse<FlowGraphPayload>(res);
}

export async function listFlows(): Promise<FlowItem[]> {
  const res = await apiFetch('/api/flows');
  return parseApiResponse<FlowItem[]>(res);
}

type CreateFlowDebugInfo = {
  url: string;
  status: number;
  body: unknown;
  rawBody: string;
};

export async function createFlow(
  payload: FlowPayload,
  onDebug?: (info: CreateFlowDebugInfo) => void
): Promise<FlowItem> {
  const endpoint = '/api/flows';
  const res = await apiFetch(endpoint, {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  const rawBody = await res.text();
  let body: unknown = null;
  if (rawBody) {
    try {
      body = JSON.parse(rawBody);
    } catch {
      body = rawBody;
    }
  }

  const debugInfo = {
    url: res.url || buildApiUrl(endpoint),
    status: res.status,
    body,
    rawBody
  };

  console.info('[FLOW CREATE API CLIENT]', {
    url: debugInfo.url,
    status: debugInfo.status,
    json: debugInfo.body
  });
  onDebug?.(debugInfo);

  if (!res.ok) {
    throw new Error(`HTTP ${res.status}: ${rawBody}`);
  }

  if (res.status === 204) {
    return undefined as FlowItem;
  }

  return body as FlowItem;
}

export type UpdateFlowApiResult = { ok: boolean; status: number; data: FlowItem | null };

export async function updateFlow(
  flowId: string,
  payload: Pick<FlowPayload, 'name' | 'description' | 'trigger_type' | 'trigger_value'>
): Promise<UpdateFlowApiResult> {
  const endpoint = `/api/flows/${flowId}`;
  console.info('[FLOW EDIT REQUEST URL]', endpoint);
  console.info('[FLOW EDIT SAVE PAYLOAD]', payload);

  const res = await apiFetch(endpoint, {
    method: 'PUT',
    body: JSON.stringify(payload)
  });

  console.info('[FLOW EDIT RESPONSE STATUS]', res.status);
  const bodyText = await res.text();
  console.info('[FLOW EDIT RESPONSE BODY]', bodyText);

  let bodyJson: FlowItem | null = null;
  if (bodyText) {
    try {
      bodyJson = JSON.parse(bodyText) as FlowItem;
    } catch {
      bodyJson = null;
    }
  }

  return { ok: res.ok, status: res.status, data: bodyJson };
}

export async function updateFlowStatus(flowId: string, isActive: boolean): Promise<FlowItem> {
  const res = await apiFetch(`/api/flows/${flowId}/status`, {
    method: 'PATCH',
    body: JSON.stringify({ is_active: isActive }),
  });
  return parseApiResponse<FlowItem>(res);
}

export async function deleteFlow(flowId: string): Promise<DeleteFlowResponse> {
  const res = await apiFetch(`/api/flows/${flowId}`, {
    method: 'DELETE'
  });

  return parseApiResponse<DeleteFlowResponse>(res);
}

export async function duplicateFlow(flowId: string): Promise<FlowItem> {
  const res = await apiFetch(`/api/flows/${flowId}/duplicate`, {
    method: 'POST'
  });
  return parseApiResponse<FlowItem>(res);
}

export async function listFlowVersions(flowId: string): Promise<FlowVersionItem[]> {
  const res = await apiFetch(`/api/flows/${flowId}/versions`);
  return parseApiResponse<FlowVersionItem[]>(res);
}

export async function restoreFlowVersion(flowId: string, versionId: string): Promise<FlowItem> {
  const res = await apiFetch(`/api/flows/${flowId}/restore/${versionId}`, {
    method: 'POST'
  });
  return parseApiResponse<FlowItem>(res);
}

export async function getFlowAnalytics(flowId: string, period: string = "7d", version?: string): Promise<FlowAnalytics> {
  const params = new URLSearchParams({ range: period });
  if (version) params.set("version", version);
  const res = await apiFetch(`/api/flows/${flowId}/analytics?${params.toString()}`);
  return parseApiResponse<FlowAnalytics>(res);
}

export async function getSystemSettings(): Promise<SystemSettings> {
  const res = await apiFetch('/api/settings');
  return parseApiResponse<SystemSettings>(res);
}

export async function updateSystemSettings(payload: SystemSettingsPayload): Promise<SystemSettings> {
  const res = await apiFetch('/api/settings', {
    method: 'PUT',
    body: JSON.stringify(payload)
  });
  return parseApiResponse<SystemSettings>(res);
}

export async function listWhatsAppProviders(): Promise<WhatsAppProvider[]> {
  const res = await apiFetch('/api/whatsapp/providers');
  return parseApiResponse<WhatsAppProvider[]>(res);
}
export async function createWhatsAppProvider(payload: Record<string, unknown>): Promise<WhatsAppProvider> {
  const response = await apiFetch('/api/whatsapp/providers', { method: 'POST', body: JSON.stringify(payload) });
  if (response.status === 409) {
    console.error(
      "[PROVIDER CREATE ERROR]",
      await response.clone().text()
    );
  }
  return parseApiResponse<WhatsAppProvider>(response);
}

export async function updateWhatsAppProvider(providerId: string, payload: Record<string, unknown>): Promise<WhatsAppProvider> {
  const res = await apiFetch(`/api/whatsapp/providers/${providerId}`, { method: 'PATCH', body: JSON.stringify(payload) });
  return parseApiResponse<WhatsAppProvider>(res);
}

export async function activateWhatsAppProvider(providerId: string): Promise<WhatsAppProvider> {
  const res = await apiFetch(`/api/whatsapp/providers/${providerId}/activate`, { method: 'POST' });
  return parseApiResponse<WhatsAppProvider>(res);
}
export async function deleteWhatsAppProvider(providerId: string): Promise<void> {
  const res = await apiFetch(`/api/whatsapp/providers/${providerId}`, { method: 'DELETE' });
  return parseApiResponse<void>(res);
}

export async function testWhatsAppProvider(providerId: string) {
  const res = await apiFetch(`/api/whatsapp/providers/${providerId}/test`, { method: 'POST' });
  return parseApiResponse<{ok:boolean;status:string;message:string}>(res);
}

export async function getMetaIntegrationStatus(): Promise<Record<string, unknown>> {
  const res = await apiFetch('/api/integrations/meta/status');
  return parseApiResponse<Record<string, unknown>>(res);
}

export async function getMetaConnectUrl(connection_type: 'cloud_api' | 'cloud_api_coexistence' = 'cloud_api'): Promise<{ url: string; state?: string; connection_type: string }> {
  const res = await apiFetch(`/api/integrations/meta/connect-url?connection_type=${encodeURIComponent(connection_type)}`);
  return parseApiResponse<{ url: string; state?: string; connection_type: string }>(res);
}

export async function disconnectMetaIntegration(): Promise<{ ok: boolean }> {
  const res = await apiFetch('/api/integrations/meta/disconnect', { method: 'POST' });
  return parseApiResponse<{ ok: boolean }>(res);
}

export async function listTemplates(): Promise<WhatsAppTemplate[]> { const res = await apiFetch('/api/whatsapp/templates'); return parseApiResponse<WhatsAppTemplate[]>(res); }
export async function createTemplate(payload: Record<string, unknown>): Promise<WhatsAppTemplate> { const res = await apiFetch('/api/whatsapp/templates', { method:'POST', body: JSON.stringify(payload)}); return parseApiResponse<WhatsAppTemplate>(res); }
export async function submitTemplate(templateId: string): Promise<WhatsAppTemplate> { const res = await apiFetch(`/api/whatsapp/templates/${templateId}/submit`, {method:'POST'}); return parseApiResponse<WhatsAppTemplate>(res); }
export async function syncTemplates(){ const res = await apiFetch('/api/whatsapp/templates/sync', {method:'POST'}); return parseApiResponse<{ok:boolean;message:string;count:number}>(res); }



export async function testSendWhatsAppTemplate(templateId: string, payload: { provider_id: string; to: string; variables: Record<string, string> }) {
  const res = await apiFetch(`/api/whatsapp/templates/${templateId}/test-send`, {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  if (!res.ok) {
    const errorBody = await res.json().catch(() => ({}));
    const error = new Error(errorBody?.detail || `HTTP ${res.status}`) as Error & { meta_error?: string; meta_code?: number | string };
    error.meta_error = errorBody?.meta_error;
    error.meta_code = errorBody?.meta_code;
    throw error;
  }

  return res.json() as Promise<{ ok: boolean; provider_message_id?: string; raw?: Record<string, unknown> }>;
}

export async function listWhatsAppCampaigns(): Promise<WhatsAppCampaign[]> { const res = await apiFetch('/api/whatsapp/campaigns'); return parseApiResponse<WhatsAppCampaign[]>(res); }
export async function createWhatsAppCampaign(payload: Record<string, unknown>): Promise<WhatsAppCampaign> { const res = await apiFetch('/api/whatsapp/campaigns', { method:'POST', body: JSON.stringify(payload)}); return parseApiResponse<WhatsAppCampaign>(res); }
export async function getWhatsAppCampaign(campaignId: string): Promise<WhatsAppCampaign> { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}`); return parseApiResponse<WhatsAppCampaign>(res); }
export async function updateWhatsAppCampaign(campaignId: string, payload: Record<string, unknown>): Promise<WhatsAppCampaign> { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}`, { method:'PUT', body: JSON.stringify(payload)}); return parseApiResponse<WhatsAppCampaign>(res); }
export async function deleteWhatsAppCampaign(campaignId: string): Promise<void> { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}`, { method:'DELETE' }); return parseApiResponse<void>(res); }
export async function importWhatsAppCampaignRecipients(campaignId: string, recipients: Array<Record<string, unknown>>) { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}/recipients/import`, { method:'POST', body: JSON.stringify({ recipients })}); return parseApiResponse<{ok:boolean;imported:number}>(res); }
export async function startWhatsAppCampaign(campaignId: string) { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}/start`, { method:'POST' }); return parseApiResponse<WhatsAppCampaign>(res); }
export async function pauseWhatsAppCampaign(campaignId: string) { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}/pause`, { method:'POST' }); return parseApiResponse<WhatsAppCampaign>(res); }
export async function resumeWhatsAppCampaign(campaignId: string) { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}/resume`, { method:'POST' }); return parseApiResponse<WhatsAppCampaign>(res); }
export async function cancelWhatsAppCampaign(campaignId: string) { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}/cancel`, { method:'POST' }); return parseApiResponse<WhatsAppCampaign>(res); }
export async function listWhatsAppCampaignRecipients(campaignId: string): Promise<WhatsAppCampaignRecipient[]> { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}/recipients`); return parseApiResponse<WhatsAppCampaignRecipient[]>(res); }

export type CampaignAnalyticsSummary = { campaigns_created:number; campaigns_completed:number; total_recipients:number; total_sent:number; total_delivered:number; total_read:number; total_failed:number; delivery_rate:number|null; read_rate:number|null; failure_rate:number|null; timestamp_basis?: Record<string,string> };
export type CampaignAnalyticsRow = WhatsAppCampaign & { template_name?: string|null; template_category?: string|null; template_language?: string|null; delivery_rate?: number|null; read_rate?: number|null; failure_rate?: number|null; duration_seconds?: number|null };
export type CampaignAnalyticsPage = { items: CampaignAnalyticsRow[]; page:number; page_size:number; total:number };
export type TemplateAnalyticsRow = { template_id:string; template_name:string; category?:string|null; language?:string|null; campaigns:number; total_recipients:number; total_sent:number; total_delivered:number; total_read:number; total_failed:number; delivery_rate:number|null; read_rate:number|null };
export type TimelineAnalytics = { grain:string; items:Array<{ bucket:string; sent:number; delivered:number; read:number; failed:number }> };
export type FailureAnalyticsRow = { category:string; message:string; recommendation:string; count:number; percent:number; codes:string[] };
export type HeatmapAnalytics = { sufficient_data:boolean; items:Array<{ weekday:number; hour:number; count:number }> };
function campaignAnalyticsQuery(params: Record<string, string | number | undefined | null>) { const q = new URLSearchParams(); Object.entries(params).forEach(([k,v]) => { if (v !== undefined && v !== null && String(v) !== '') q.set(k, String(v)); }); const s = q.toString(); return s ? `?${s}` : ''; }
export async function getCampaignAnalyticsSummary(params: Record<string, string | number | undefined | null>): Promise<CampaignAnalyticsSummary> { const res = await apiFetch(`/api/whatsapp/campaigns/analytics/summary${campaignAnalyticsQuery(params)}`); return parseApiResponse<CampaignAnalyticsSummary>(res); }
export async function getCampaignAnalyticsTimeline(params: Record<string, string | number | undefined | null>): Promise<TimelineAnalytics> { const res = await apiFetch(`/api/whatsapp/campaigns/analytics/timeline${campaignAnalyticsQuery(params)}`); return parseApiResponse<TimelineAnalytics>(res); }
export async function getCampaignAnalyticsByCampaign(params: Record<string, string | number | undefined | null>): Promise<CampaignAnalyticsPage> { const res = await apiFetch(`/api/whatsapp/campaigns/analytics/by-campaign${campaignAnalyticsQuery(params)}`); return parseApiResponse<CampaignAnalyticsPage>(res); }
export async function getCampaignAnalyticsByTemplate(params: Record<string, string | number | undefined | null>): Promise<TemplateAnalyticsRow[]> { const res = await apiFetch(`/api/whatsapp/campaigns/analytics/by-template${campaignAnalyticsQuery(params)}`); return parseApiResponse<TemplateAnalyticsRow[]>(res); }
export async function getCampaignAnalyticsFailures(params: Record<string, string | number | undefined | null>): Promise<FailureAnalyticsRow[]> { const res = await apiFetch(`/api/whatsapp/campaigns/analytics/failures${campaignAnalyticsQuery(params)}`); return parseApiResponse<FailureAnalyticsRow[]>(res); }
export async function getCampaignAnalyticsHeatmap(params: Record<string, string | number | undefined | null>): Promise<HeatmapAnalytics> { const res = await apiFetch(`/api/whatsapp/campaigns/analytics/heatmap${campaignAnalyticsQuery(params)}`); return parseApiResponse<HeatmapAnalytics>(res); }
export function campaignAnalyticsExportUrl(params: Record<string, string | number | undefined | null>) { return `/api/whatsapp/campaigns/analytics/export${campaignAnalyticsQuery(params)}`; }

export async function importWhatsAppCampaignRecipientsFromContacts(campaignId: string, payload: Record<string, unknown>) { const res = await apiFetch(`/api/whatsapp/campaigns/${campaignId}/recipients/import-from-contacts`, { method:'POST', body: JSON.stringify(payload)}); return parseApiResponse<{ok:boolean;imported:number}>(res); }



export async function updateContact(contactId: string, payload: Record<string, unknown>) {
  const res = await apiFetch(`/api/contacts/${contactId}`, {
    method: 'PATCH',
    body: JSON.stringify(payload)
  });
  return parseApiResponse<CRMContact>(res);
}

export async function updateContactCustomFields(contactId: string, payload: Record<string, unknown>) {
  const res = await apiFetch(`/api/contacts/${contactId}/custom-fields`, {
    method: "PATCH",
    body: JSON.stringify(payload)
  });
  return parseApiResponse(res);
}

export async function forgotPassword(email: string, turnstileToken: string): Promise<{ message: string }> {
  const res = await apiFetch('/api/forgot-password', { method: 'POST', body: JSON.stringify({ email, turnstile_token: turnstileToken }) });
  return parseApiResponse<{ message: string }>(res);
}

export async function resetPassword(token: string, new_password: string, confirm_password: string): Promise<{ message: string }> {
  const res = await apiFetch('/api/reset-password', { method: 'POST', body: JSON.stringify({ token, new_password, confirm_password }) });
  return parseApiResponse<{ message: string }>(res);
}


export async function getGoogleCalendarStatus(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/google-calendar/status${query}`);
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function disconnectGoogleCalendar(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/google-calendar/disconnect${query}`, { method: 'DELETE' });
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function disconnectGoogle(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/connections/google${query}`, { method: 'DELETE' });
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export function getGoogleCalendarConnectUrl(returnTo?: string): string {
  const tenant = getTenantSlugOrId();
  if (!tenant) throw new Error('Tenant atual não encontrado para conectar o Google Calendar.');
  const params = new URLSearchParams({ tenant_slug: tenant });
  if (returnTo) params.set('return_to', returnTo);
  return buildApiUrl(`/api/integrations/google-calendar/connect?${params.toString()}`);
}


export async function getGmailStatus(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/gmail/status${query}`);
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function disconnectGmail(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/gmail/disconnect${query}`, { method: 'DELETE' });
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export function getGmailConnectUrl(): string {
  const tenant = getTenantSlugOrId();
  if (!tenant) throw new Error('Tenant atual não encontrado para conectar o Gmail.');
  const path = `/api/integrations/gmail/connect-url?tenant_slug=${encodeURIComponent(tenant)}`;
  const url = buildApiUrl(path);
  console.info('GMAIL_OAUTH_CONNECT_URL_REQUESTED', {
    provider: 'gmail',
    callback_path: '/api/integrations/gmail/callback',
    scopes: [
      'https://www.googleapis.com/auth/gmail.readonly',
      'https://www.googleapis.com/auth/gmail.compose',
      'https://www.googleapis.com/auth/gmail.send',
      'openid',
      'email',
      'profile',
    ],
    connect_path: path,
    connect_url: url,
    tenant_slug: tenant,
  });
  return url;
}

export async function getGoogleDriveStatus(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/google-drive/status${query}`);
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function disconnectGoogleDrive(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/google-drive/disconnect${query}`, { method: 'POST' });
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export function getGoogleDriveConnectUrl(): string {
  const tenant = getTenantSlugOrId();
  if (!tenant) throw new Error('Tenant atual não encontrado para conectar o Google Drive.');
  return buildApiUrl(`/api/integrations/google-drive/connect-url?tenant_slug=${encodeURIComponent(tenant)}`);
}

export async function getGoogleSheetsStatus(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/google-sheets/status${query}`);
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function disconnectGoogleSheets(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/google-sheets/disconnect${query}`, { method: 'POST' });
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export function getGoogleSheetsConnectUrl(): string {
  const tenant = getTenantSlugOrId();
  if (!tenant) throw new Error('Tenant atual não encontrado para conectar o Google Sheets.');
  return buildApiUrl(`/api/integrations/google-sheets/connect-url?tenant_slug=${encodeURIComponent(tenant)}`);
}

export async function getSuitableStatus(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/suitable/status${query}`);
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function connectSuitable(apiKey: string): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/suitable/connect${query}`, {
    method: 'POST',
    body: JSON.stringify({ api_key: apiKey, metadata: { credential_source: 'manual_api_key' } })
  });
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function saveSuitableApiKey(apiKey: string): Promise<GoogleCalendarConnectionStatus> {
  return connectSuitable(apiKey);
}

export async function disconnectSuitable(): Promise<GoogleCalendarConnectionStatus> {
  const tenant = getTenantSlugOrId();
  const query = tenant ? `?tenant_slug=${encodeURIComponent(tenant)}` : '';
  const res = await apiFetch(`/api/integrations/suitable/disconnect${query}`, { method: 'POST' });
  return parseApiResponse<GoogleCalendarConnectionStatus>(res);
}

export async function getAccountMe(): Promise<AccountMe> {
  const res = await apiFetch('/api/account/me');
  return parseApiResponse<AccountMe>(res);
}

export async function updateAccountProfile(payload: Partial<AccountProfile>): Promise<AccountProfile> {
  const res = await apiFetch('/api/account/profile', { method: 'PUT', body: JSON.stringify(payload) });
  return parseApiResponse<AccountProfile>(res);
}

export async function updateAccountPreferences(payload: AccountPreferences): Promise<AccountPreferences> {
  const res = await apiFetch('/api/account/preferences', { method: 'PUT', body: JSON.stringify(payload) });
  return parseApiResponse<AccountPreferences>(res);
}

export async function getAccountSecurity(): Promise<AccountSecurity> {
  const res = await apiFetch('/api/account/security');
  return parseApiResponse<AccountSecurity>(res);
}

export async function updateAccountPassword(payload: { current_password: string; new_password: string; confirm_password: string }): Promise<{ message: string }> {
  const res = await apiFetch('/api/account/security/password', { method: 'POST', body: JSON.stringify(payload) });
  return parseApiResponse<{ message: string }>(res);
}

export async function revokeAccountSession(sessionId: string): Promise<{ message: string }> {
  const res = await apiFetch(`/api/account/security/sessions/${sessionId}/revoke`, { method: 'POST' });
  return parseApiResponse<{ message: string }>(res);
}

export async function revokeOtherAccountSessions(): Promise<{ message: string; revoked_count: number }> {
  const res = await apiFetch('/api/account/security/sessions/revoke-others', { method: 'POST' });
  return parseApiResponse<{ message: string; revoked_count: number }>(res);
}

export async function listAuditLogs(filters: { user_id?: string; action?: string; start_date?: string; end_date?: string } = {}): Promise<AuditLog[]> {
  const params = new URLSearchParams();
  Object.entries(filters).forEach(([key, value]) => { if (value) params.set(key, value); });
  const res = await apiFetch(`/api/security/audit${params.toString() ? `?${params.toString()}` : ''}`);
  return parseApiResponse<AuditLog[]>(res);
}

export async function listWorkspaceUsers(): Promise<WorkspaceUser[]> {
  const res = await apiFetch('/api/workspace/users');
  return parseApiResponse<WorkspaceUser[]>(res);
}

export async function inviteWorkspaceUser(payload: { name: string; email: string; role: string }): Promise<WorkspaceUser> {
  const res = await apiFetch('/api/workspace/users', { method: 'POST', body: JSON.stringify(payload) });
  return parseApiResponse<WorkspaceUser>(res);
}

export async function updateWorkspaceUser(userId: string, payload: { name?: string; role?: string; status?: string }): Promise<WorkspaceUser> {
  const res = await apiFetch(`/api/workspace/users/${userId}`, { method: 'PATCH', body: JSON.stringify(payload) });
  return parseApiResponse<WorkspaceUser>(res);
}

export async function deactivateWorkspaceUser(userId: string): Promise<WorkspaceUser> {
  const res = await apiFetch(`/api/workspace/users/${userId}/deactivate`, { method: 'POST' });
  return parseApiResponse<WorkspaceUser>(res);
}


export type TaskFilters = {
  status?: string;
  priority?: string;
  assigned_to?: string;
  overdue?: boolean;
  conversation_id?: string;
  contact_id?: string;
};

function buildTaskQuery(filters: TaskFilters = {}) {
  const params = new URLSearchParams();
  Object.entries(filters).forEach(([key, value]) => {
    if (value === undefined || value === null || value === '') return;
    params.set(key, String(value));
  });
  const query = params.toString();
  return query ? `?${query}` : '';
}

export async function listTasks(filters: TaskFilters = {}): Promise<TaskItem[]> {
  const res = await apiFetch(`/api/tasks${buildTaskQuery(filters)}`);
  return parseApiResponse<TaskItem[]>(res);
}

export async function updateTask(taskId: string, payload: TaskUpdatePayload): Promise<TaskItem> {
  const res = await apiFetch(`/api/tasks/${taskId}`, { method: 'PATCH', body: JSON.stringify(payload) });
  return parseApiResponse<TaskItem>(res);
}

export async function completeTask(taskId: string): Promise<TaskItem> {
  const res = await apiFetch(`/api/tasks/${taskId}/complete`, { method: 'POST' });
  return parseApiResponse<TaskItem>(res);
}

export type AIExecution = {
  id: string;
  tenant_id: string;
  conversation_id: string | null;
  session_id: string | null;
  flow_id: string | null;
  flow_version_id: string | null;
  node_id: string;
  node_type: string;
  provider: string | null;
  model: string | null;
  started_at: string;
  finished_at: string | null;
  latency_ms: number | null;
  status: string;
  input_size: number | null;
  output_size: number | null;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  total_tokens: number | null;
  retrieval_mode: string | null;
  confidence: number | null;
  fallback_used: boolean;
  created_at: string;
  metadata: Record<string, unknown>;
};

export type AIExecutionsResponse = {
  items: AIExecution[];
  page: number;
  page_size: number;
  total: number;
  metrics: {
    today: number;
    avg_latency_ms: number;
    fallback_percent: number;
    avg_confidence: number | null;
    top_providers: Array<{ name: string; count: number }>;
    top_models: Array<{ name: string; count: number }>;
  };
};

export async function listAIExecutions(filters: Record<string, string | number | boolean | undefined | null> = {}): Promise<AIExecutionsResponse> {
  const params = new URLSearchParams();
  Object.entries(filters).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== '') params.set(key, String(value));
  });
  const res = await apiFetch(`/api/ai/executions${params.toString() ? `?${params.toString()}` : ''}`);
  return parseApiResponse<AIExecutionsResponse>(res);
}

export async function getAIExecution(id: string): Promise<AIExecution> {
  const res = await apiFetch(`/api/ai/executions/${id}`);
  return parseApiResponse<AIExecution>(res);
}
