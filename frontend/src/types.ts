// A person. Created by the booking that names them, never by signing up. Payer, attendee, or both.
export interface Contact {
  id: number
  first_name: string
  last_name: string
  email: string | null   // null for a dependent who has none of their own
  phone: string | null
  grade: number | null
  birthday: string | null   // YYYY-MM-DD
  verified_at: string | null   // set once they prove the inbox; nothing writes it until auth
}

// What GET /contacts/ returns: a Contact plus how they've actually been used. Roles are derived
// from the bookings at read time, never stored on the person — the same human is a payer on one
// booking and an attendee on another. 0/0 means added by hand, not yet booked.
export interface ContactListRow extends Contact {
  created: string
  enrollment: Enrollment | null   // null for anyone not enrolled
}

// Page numbers, not a cursor: the roster is jumped around and shows a total, which is the random
// access a cursor trades away. Opposite call from bookings, for the opposite access pattern.
export interface ContactPagedResponse {
  items: ContactListRow[]
  total: number
}

export interface ContactRelationships {
  manages: Contact[]
  managed_by: Contact[]
}

export type RateUnit = 'per_session' | 'per_hour' | 'per_month'

// A named, immutable price. Only the name can change; archived = not offered for new sign-ups or links.
export interface Rate {
  id: number
  name: string
  amount: number
  unit: RateUnit
  included_minutes: number | null   // monthly only
  overage_amount: number | null     // monthly only
  archived_at: string | null
}

// One dated row: this rate, from this date. Never edited; a change is a new row.
export interface EnrollmentRate {
  id: number
  effective_from: string
  rate: Rate
}

// An arrangement a client has: many per contact over time, never overlapping. UTC timestamps.
export interface Enrollment {
  id: number
  contact_id: number
  started_at: string
  ended_at: string | null   // null = still enrolled; a subscription's is set only by cancel
  payer_id: number | null
  rates: EnrollmentRate[]   // oldest first; rows after the current one are scheduled changes
  current_rate: Rate
}

export interface Tutor {
  id: number
  first_name: string
  last_name: string
  pay_rate: number
  is_active: boolean
  calendar_id: string | null
  check_calendar_conflicts: boolean
}

export interface Lesson {
  id: number
  enrollment_id: number
  tutor_id: number
  date: string
  hrs: number | null
  fee: number
  tutor_payout: number
  is_fee_overridden: boolean
  is_tutor_payout_overridden: boolean
  pay_status: boolean
  notes: string | null
}


export interface ScheduleDay {
  id: number
  day_of_week: number
  start_time: string
  end_time: string
}

export interface Schedule {
  id: number
  tutor_id: number
  name: string
  is_default: boolean
  timezone: string
  days: ScheduleDay[]
}

export interface LessonEdit {
  date: string
  hrs: number | string
  feeOverride: number | string
  tutorPayOverride: number | string
  payStatus: boolean
  notes: string | null
}

export interface BookingLinkAvailability {
  id: number
  booking_link_id: number
  tutor_id: number
  schedule_id: number
}

export type BookingLinkStatus = 'active' | 'paused' | 'archived'

export interface BookingType {
  id: number
  label: string
  color: string | null
}

export interface BookingLink {
  id: number
  slug: string
  booking_type_id: number | null
  status: BookingLinkStatus
  archived_at: string | null
  description: string | null
  recurring: boolean
  duration_minutes: number
  min_duration_minutes: number | null
  max_duration_minutes: number | null
  count: number | null
  expires_on: string | null
  booker_can_set_recur_until: boolean
  booker_can_set_count: boolean
  rate_id: number | null   // hourly or per session only
  rate: Rate | null
  buffer_minutes: number | null
  interval_minutes: number | null
  cancel_mode: string
  cancel_notice_minutes: number | null
  reschedule_mode: string
  reschedule_notice_minutes: number | null
  // Acting on a whole series — no notice window, so the mode is the verdict.
  series_cancel_mode: string
  series_reschedule_mode: string
  limit_duration_minutes: number | null
  limit_per_day: number | null
  limit_per_week: number | null
  limit_per_month: number | null
  limit_per_booker: number | null
  limit_future_bookings_days: number | null
  only_show_first_slot: boolean | null
  availability: BookingLinkAvailability[]
}

export interface AvailableSlot {
  tutor_id: number
  start: string
  end: string
}

export interface Booking {
  id: string
  series_id: string | null
  tutor_id: number
  booking_link_id: number
  booking_type_id: number | null
  // Who is responsible and who attends. The same contact when someone books for themselves.
  payer: Contact
  attendee: Contact
  sms_opt_in: boolean
  guest_reminder_phone: string | null   // frozen for guests; null once the contact is claimed
  start: string
  end: string
  status: string   // confirmed | no_show | cancelled | rescheduled
  rescheduled_to: string | null
  rescheduled_from: string | null
  google_event_id: string
  // Frozen at creation; cancel_action is the verdict computed from these plus time-until.
  cancel_mode: string
  cancel_notice_minutes: number | null
  reschedule_mode: string
  reschedule_notice_minutes: number | null
  cancel_action: 'auto' | 'request' | 'blocked'
  reschedule_action: 'auto' | 'request' | 'blocked'
  request: BookingRequest | null
  charge: number | null
  description: string | null  // admin note
  // Only set by GET /bookings/?billable=true: what it would bill now. Null there means unpriced.
  billable_amount: number | null
}

export interface BookingSeries {
  id: string
  tutor_id: number
  booking_link_id: number
  booking_type_id: number | null
  payer: Contact
  attendee: Contact
  sms_opt_in: boolean
  guest_reminder_phone: string | null
  created: string
  last_modified: string
  dtstart: string
  dtend: string
  status: string | null
  until: string | null
  rescheduled_to: string | null
  rescheduled_from: string | null
  is_active: boolean
  google_event_id: string | null
  // The occurrence four are the template each occurrence copies; the series two govern acting on
  // the series itself, and cancel_action here is just series_cancel_mode (no notice window).
  cancel_mode: string
  cancel_notice_minutes: number | null
  reschedule_mode: string
  reschedule_notice_minutes: number | null
  series_cancel_mode: string
  series_reschedule_mode: string
  cancel_action: 'auto' | 'request' | 'blocked'
  reschedule_action: 'auto' | 'request' | 'blocked'
  request: BookingRequest | null
}

export interface TutorFacetOption {
  id: number
  first_name: string
  last_name: string
}

export interface BookingLinkFacetOption {
  id: number
  slug: string
}

export interface BookingTypeFacetOption {
  id: number
  label: string
  color: string | null
}

// An ordinary FK facet now that a booking points at a contact — no more "First|Last" pairs.
export interface AttendeeFacetOption {
  id: number
  first_name: string
  last_name: string
}

export interface BookingFacets {
  tutors: TutorFacetOption[]
  booking_links: BookingLinkFacetOption[]
  booking_types: BookingTypeFacetOption[]
  attendees: AttendeeFacetOption[]
}

export interface BookingListResponse {
  items: Booking[]
  total: number | null
  has_more: boolean
  page_size: number
  facets: BookingFacets
}

export interface BookingSeriesListResponse {
  items: BookingSeries[]
  facets: BookingFacets
}

export interface BookingSeriesOccurrencesResponse {
  items: Booking[]
  total: number | null
  has_more: boolean
}

export interface BookingRequest {
  id: number
  booking_id: number | null
  booking_series_id: number | null
  type: string // 'cancel_occurrence' | 'reschedule_occurrence' | 'cancel_series' | 'reschedule_series'
  status: string // 'pending' | 'approved' | 'denied'
  requested_start: string | null
  requested_end: string | null
  requested_tutor_id: number | null
  reason: string | null
  created_at: string
}
// A line is generated once and frozen. `amount` is what it was computed at and never changes;
// `charged_amount` applies whichever adjustment is set. "Was $80, now $60" reads off both.
// Exactly one of the three source ids is set, and all three can go null if the source is deleted.
export interface InvoiceLine {
  id: number
  description: string
  amount: number | null           // null: unpriced
  adjustment_amount: number | null
  adjustment_percent: number | null
  charged_amount: number | null   // null while unpriced
  enrollment_id: number | null
  // The session's public id. Null once the session is gone or the invoice was voided.
  booking_id: string | null
  booking_start: string | null
  booking_end: string | null
  invoice_item_id: number | null
}

export interface Invoice {
  id: string              // public_id
  payer_id: number
  payer_name: string
  payer_email: string | null
  subscription_enrollment_id: number | null   // set on subscription invoices only
  period_start: string | null   // UTC, half-open [start, end); null = ad-hoc
  period_end: string | null
  status: 'draft' | 'finalized' | 'void'
  payment_status: 'unpaid' | 'paid'
  number: string | null   // allocated at finalize, so null on a draft
  total: number
  sent_at: string | null
  paid_at: string | null
  created: string
  lines: InvoiceLine[]
  unpriced_count: number   // finalize refuses until 0
  diff: InvoiceDiff | null   // drafts only, on GET /invoices/{id}
}

export interface InvoicePagedResponse {
  items: Invoice[]
  total: number
}

// How a draft differs from drafting it fresh now. Refresh applies all of it; finalize needs it clean.
export interface DiffLine {
  line_id: number | null   // null for a line that doesn't exist yet (new)
  description: string
  amount: number | null
  booking_start: string | null
  booking_end: string | null
}

export interface DiffChange {
  line_id: number
  was: DiffLine
  now: DiffLine
  drops_adjustment: boolean
}

export interface InvoiceDiff {
  changed: DiffChange[]
  gone: DiffLine[]
  new: DiffLine[]
  is_clean: boolean
}

export interface InvoiceRefreshResponse {
  invoice: Invoice
  applied: InvoiceDiff
}

// GET /invoices/missed: what should have been billed and wasn't
export interface MissedCycle {
  enrollment_id: number
  cycle_start: string
}

export interface Missed {
  calendar_sessions: Booking[]
  calendar_items: InvoiceItem[]
  subscription_sessions: Booking[]
  subscription_items: InvoiceItem[]
  cycles: MissedCycle[]
  count: number
}

// An amount with no session behind it, billed by the period its issued_at falls in.
export interface InvoiceItem {
  id: number
  payer_id: number
  attendee_id: number | null   // null: payer-level, always the calendar invoice
  description: string
  amount: number
  issued_at: string
  created: string
}




// Business-wide singleton. billing_automation_enabled gates the monthly drafting job.
export interface Settings {
  id: number
  business_timezone: string
  billing_automation_enabled: boolean
  // True while a running series anchors to the zone, which makes changing it a 409.
  timezone_locked: boolean
}
