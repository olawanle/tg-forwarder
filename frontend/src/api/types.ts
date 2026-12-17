export interface AppSettings {
  default_delay_seconds: number;
}

export interface JobDuration {
  id: number;
  profile_id: number;
  profile_label: string;
  total: number;
  done: number;
  delay_seconds: number;
  max_slowmode_wait: number;
  created_at: string;
  updated_at: string;
  duration_seconds: number | null;
  seconds_per_target: number | null;
}

export interface LoginResponse {
  token: string;
  user_id: number;
  email: string;
  role: string;
  must_change_password: boolean;
}

export interface LoginStepResponse {
  status: "totp_required" | "totp_setup_required" | "done";
  pre_auth_token?: string;
  totp_secret?: string;
  totp_qr_data_uri?: string;
  // status === "done" only (an admin exempted this account from 2FA):
  token?: string;
  user_id?: number;
  email?: string;
  role?: string;
  must_change_password?: boolean;
}

export interface TotpSetupConfirmResponse {
  token: string;
  user_id: number;
  email: string;
  role: string;
  must_change_password: boolean;
  backup_codes: string[];
}

export interface RegenerateBackupCodesResponse {
  backup_codes: string[];
}

export interface Profile {
  id: number;
  label: string;
  phone: string | null;
  draft_message: string;
  draft_saved_message_id: number | null;
  draft_mode: string;
  draft_messages: string[];
  draft_saved_message_ids: number[];
  has_session: boolean;
  created_at: string;
  updated_at: string;
}

export interface Job {
  id: number;
  profile_id: number;
  status: string;
  message: string;
  source_message_id: number | null;
  messages: string[];
  source_message_ids: number[];
  scheduled_at: string | null;
  /** Status "paused": when it resumes after Telegram's rate limit. */
  resume_at?: string | null;
  delay_seconds: number;
  max_slowmode_wait: number;
  include_discord: boolean;
  total: number;
  done: number;
  current_name: string;
  current_detail: string;
  error: string;
  summary: Record<string, number>;
  created_at: string;
  updated_at: string;
  /** Seconds the job has been running, or ran for once it is over. */
  elapsed_seconds?: number | null;
  /** Live estimate -- only present while the job is sending. */
  eta_seconds?: number | null;
  eta_pace_seconds?: number | null;
  eta_measured?: boolean | null;
  eta_holding?: boolean | null;
}

export interface JobResult {
  id: number;
  platform: string;
  target_id: string;
  target_name: string;
  status: string;
  detail: string;
  created_at: string;
}

export type SendLogEntry = JobResult;

export interface Group {
  id: string;
  name: string;
  kind: string;
  stars_required: number;
}

export interface Skip {
  target_id: string;
  name: string;
  reason: string;
  detail: string;
  at: string;
}

export interface DiscordChannel {
  id: string;
  name: string;
  guild: string;
}

export interface SavedMessage {
  id: number;
  tag: string;
  preview: string;
  has_media: boolean;
}

export interface AdminUser {
  id: number;
  email: string;
  role: string;
  is_active: boolean;
  created_at: string;
  profile_count: number;
  default_delay_seconds: number | null;
  totp_enabled: boolean;
  totp_exempt: boolean;
  last_login_at: string | null;
  last_login_ip: string | null;
}

export interface TrendPoint {
  day: string;
  sent: number;
  errors: number;
  total: number;
}

export interface AdminUserProfileStats {
  id: number;
  label: string;
  phone: string | null;
  sent: number;
  errors: number;
  attempts: number;
  last_activity: string | null;
}

export interface LoginAuditEntry {
  stage: string;
  success: boolean;
  ip: string | null;
  detail: string;
  at: string;
}

export interface AdminUserStats {
  total_sent: number;
  total_errors: number;
  total_attempts: number;
  last_activity: string | null;
  profiles: AdminUserProfileStats[];
  distinct_login_ips_7d: number;
  recent_logins: LoginAuditEntry[];
}

/** One profile in "broadcast all profiles": what it would send, or why not. */
export interface ProfilePlan {
  profile_id: number;
  label: string;
  ready: boolean;
  reason: string;
  mode: string;
  variants: number;
  delay_seconds: number;
  max_slowmode_wait: number;
  include_discord: boolean;
  from_last_broadcast: boolean;
  preview: string;
  /** Present on the start response. */
  started?: boolean;
  job_id?: number;
}

/** Where Telegram says it sent a login code. */
export interface CodeDelivery {
  kind: string;
  length: number | null;
  hint: string | null;
  next_kind: string | null;
  timeout: number | null;
}
