export interface User {
  id: string;
  email: string;
  name: string;
  is_admin: boolean;
}

export interface Summary {
  count: number;
  raw_listing_count: number;
  duplicates_removed: number;
  priced_count: number;
  sqm_count: number;
  median_price: number | null;
  median_price_per_sqm: number | null;
  min_price: number | null;
  max_price: number | null;
  small_sample: boolean;
  mixed_assets: boolean;
}

export interface AgencyListing {
  id: string;
  source: string;
  source_listing_id: string;
  title: string;
  url: string;
  price: number | null;
  currency: string | null;
  observed_at: string;
}

export interface Listing {
  id: string;
  group_id: string;
  duplicate_count: number;
  agency_listings: AgencyListing[];
  source: string;
  source_listing_id: string;
  title: string;
  url: string;
  asset_type: string;
  source_category: string;
  district: string | null;
  area: string | null;
  location: string;
  price: number | null;
  currency: string | null;
  size_sqm: number | null;
  plot_sqm: number | null;
  price_per_sqm: number | null;
  area_basis: 'plot' | 'advertised property';
  bedrooms: number | null;
  bathrooms: number | null;
  bathrooms_as_listed: string | null;
  condition: string | null;
  observed_at: string;
}

export interface Options {
  districts: string[];
  areas: string[];
  conditions: string[];
  currencies: string[];
  assets: { value: string; label: string }[];
}

export interface Dashboard {
  summary: Summary & { area_count: number; last_observed_at: string | null; history_dates: number };
  areas: (Summary & { name: string })[];
  assets: (Summary & { name: string })[];
  trends: (Summary & { date: string })[];
  listings: Listing[];
  pagination: { page: number; page_size: number; total: number };
  options: Options;
  coverage: {
    total_listings: number;
    unique_properties: number;
    duplicates_removed: number;
    duplication_basis: string;
    sources: string[];
    price_basis: string;
    geography_basis: string;
    trend_basis: string;
  };
}

export interface ListingDetail {
  listing: Listing;
  observations: Listing[];
}

export interface DuplicateCandidate {
  left: Listing;
  right: Listing;
  evidence: string[];
  confidence: 'strong' | 'possible';
}

export interface DuplicateReview {
  left: Listing;
  right: Listing;
  decision: 'same_property' | 'different_property';
  reviewed_at: string;
}

export interface DuplicatesResponse {
  candidates: DuplicateCandidate[];
  candidate_count: number;
  reviews: DuplicateReview[];
  basis: string;
}

export type QualityStatus = 'disabled' | 'stale' | 'warning' | 'no_data' | 'collecting_baseline' | 'healthy';
export type QualityFieldStatus = 'no_data' | 'insufficient_sample' | 'drop' | 'healthy';

export interface QualityField {
  name: string;
  filled: number;
  eligible: number;
  rate: number | null;
  baseline_filled: number;
  baseline_eligible: number;
  baseline_rate: number | null;
  drop_pp: number | null;
  status: QualityFieldStatus;
}

export interface QualityCohort {
  property_type: string;
  samples: number;
  baseline_samples: number;
  fields: QualityField[];
}

export interface QualityAlarm {
  code: string;
  field: string | null;
  property_type: string | null;
  message: string;
}

export interface SourceQuality {
  source_id: string;
  enabled: boolean;
  status: QualityStatus;
  last_success_at: string | null;
  alarms: QualityAlarm[];
  parse: {
    samples: number;
    accepted: number;
    rejected: number;
    excluded: number;
    error: number;
    failure_rate: number | null;
    baseline_failure_rate: number | null;
    issues: { field: string | null; code: string; count: number }[];
  };
  cohorts: QualityCohort[];
}

export interface SourceQualityResponse {
  generated_at: string;
  recent_hours: number;
  baseline_days: number;
  minimum_samples: number;
  drop_threshold_pp: number;
  sources: SourceQuality[];
}

export interface CrawlStatus {
  scheduled: boolean;
  sources: { id: string; enabled: boolean; interval_minutes: number; running: boolean }[];
  jobs: {
    id: string;
    source: string;
    status: string;
    started_at: string | null;
    finished_at: string | null;
    discovered: number | null;
    completed: number | null;
    failed: number | null;
  }[];
}

export type View = 'overview' | 'listings' | 'trends' | 'duplicates' | 'collection' | 'team';
export type Sort = 'recent' | 'price_asc' | 'price_desc' | 'sqm_asc';
export interface Filters {
  district: string;
  area: string;
  asset_type: string;
  condition: string;
  bedrooms: string;
  min_price: string;
  max_price: string;
  min_area: string;
  max_area: string;
  q: string;
  currency: string;
  days: string;
  group_by: 'district' | 'area';
  sort: Sort;
  page: string;
  page_size: string;
}
