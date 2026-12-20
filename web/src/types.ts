export interface UserSession {
  token: string;
  user_id: string;
  username: string;
  role: string;
}

export interface DirectoryCompany {
  company?: string;
  city?: string;
  phone?: string;
  email?: string;
  website?: string;
  products?: string;
  snippet?: string;
}

export interface ResearchNewsItem {
  title?: string;
  url?: string;
}

export interface Lead {
  _id?: string;
  company?: string;
  city?: string;
  country_detected?: string;
  industry_detected?: string;
  product_type?: string;
  channel_type?: string;
  company_size?: string;
  incorporation_date?: string;
  importance?: string;
  final_score?: number;
  compliance_gaps?: string[];
  bis_certified?: boolean | null;
  gst_registered?: boolean | null;
  iec_found?: boolean | null;
  mca_active?: boolean | null;
  mca_company_type?: string;
  contact_person?: string;
  contact_email?: string;
  contact_title?: string;
  contact_confidence?: string;
  email?: string;
  phone?: string;
  linkedin_url?: string;
  twitter_url?: string;
  facebook_url?: string;
  instagram_url?: string;
  youtube_url?: string;
  whatsapp_url?: string;
  active_website?: string;
  website?: string;
  ai_summary?: string;
  products?: string[] | string;
  domain_authority?: number;
  searched_query?: string;
  created_at?: string;
  annual_turnover?: string;
  certifications?: string[];
  export_markets?: string[];
  usp?: string;
  key_customers?: string[];
  llm_score?: number;
  grok_score?: number;
  is_valid_lead?: boolean;
  rejection_reason?: string;
  is_directory?: boolean;
  directory_count?: number;
  directory_companies?: DirectoryCompany[];
  content?: string;
  source?: string;
  name?: string;
  profile?: string;
  snippet?: string;
  email_verification?: { status?: string; score?: number; provider?: string; note?: string; [key: string]: unknown };
  phone_verification?: { status?: string; country?: string; provider?: string; note?: string; [key: string]: unknown };
  lead_score_100?: number;
  score_breakdown?: Record<string, { weight?: number; score?: number; normalized?: number }>;
  score_reasons?: string[];
  missing_info?: string[];
  score_evidence?: string[];
  scraped_urls?: string[];
  opportunities?: { service?: string; applicability?: string; registration_status?: string; reason?: string }[];
  bis_status?: string;
  gst_status?: string;
  dgft_status?: string;
  mca_status?: string;
  _research_signals?: string[];
  _research_news?: ResearchNewsItem[];
  _research_social?: Record<string, string>;
  [key: string]: unknown;
}

export interface SearchJobStatus {
  job_id?: string;
  query?: string;
  status?: string;
  saved_total?: number;
  pages_scanned?: number;
  ask_continue?: boolean;
  error?: string;
}

export interface AssistantTurn {
  question: string;
  answer: string;
  field: string;
}

export interface AssistantStatus {
  status?: string;
  stage?: string;
  stage_detail?: {
    query?: string;
    count?: number;
    done?: number;
    total?: number;
    verified_so_far?: number;
  };
  verified_count?: number;
  total_candidates?: number;
  error?: string;
}

export interface FilterState {
  query: string;
  country: string;
  state: string;
  city: string;
  industry: string;
  channel: string;
  importance: string;
  minScore: number;
  sort: string;
  hasEmail: boolean;
  hasPhone: boolean;
  gapsOnly: boolean;
  qualityThreshold: number;
  scanAll: boolean;
}
