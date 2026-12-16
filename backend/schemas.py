from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, computed_field, model_validator
from datetime import UTC, date, time, datetime
from typing import Annotated, Literal

from policy import get_cancel_action, get_reschedule_action, minutes_until
from billing import line_charged_amount

#todo: consider patch instead of put for updates, as it allows for partial updates and is more flexible but more complex to implement. put requires the entire object to be sent, which can be simpler but less efficient for updates that only change a few fields.
#todo: tutor_payout divides by the enrollment rate when a cancelled lesson has a fee_override — guard against rate 0 and rate None.


class _Input(BaseModel):
    """Base for every request body. Rejects unknown fields instead of dropping them.

    Pydantic's default is extra='ignore', so a client sending a field the server no longer accepts
    gets a 200 and a silent no-op — a save that reports success and changes nothing. Tolerating that
    only earns its keep when clients deploy independently (a public API, a mobile app in the wild).
    Ours is one frontend shipped from this repo, so drift is a bug and should say so.
    """
    model_config = ConfigDict(extra="forbid")


class SettingsUpdate(_Input):
    business_timezone: str
    # Off by default: the monthly job drafts real invoices for real clients.
    billing_automation_enabled: bool = False


class SettingsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    business_timezone: str
    billing_automation_enabled: bool
    # Set by the router, not a column: whether an active series currently anchors to the zone. Lets
    # the UI disable the field with a reason instead of offering a change that would 409.
    timezone_locked: bool = False


class TutorCreate(_Input):
    first_name: str
    last_name: str
    pay_rate: float = Field(ge=0)
    is_active: bool = True
    calendar_id: str | None = None
    check_calendar_conflicts: bool = False


class TutorUpdate(_Input):
    pay_rate: float = Field(ge=0)
    is_active: bool
    calendar_id: str | None = None
    check_calendar_conflicts: bool = False


class TutorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    first_name: str
    last_name: str
    pay_rate: float
    is_active: bool
    calendar_id: str | None = None
    check_calendar_conflicts: bool = False

#todo: add auto grade incrementing every summer
class ContactCreate(_Input):
    first_name: str
    last_name: str
    email: str | None = None
    phone: str | None = None
    grade: int | None = None
    birthday: date | None = None


class EnrollmentCreate(_Input):
    contact_id: int
    # Hourly / per session: required. Subscriptions: optional; left out means now.
    started_at: AwareDatetime | None = None
    # Null means still enrolled. Can be in the future. Subscriptions: leave out; only cancel sets it.
    ended_at: AwareDatetime | None = None
    # The rate it starts on: one from the list, or a custom one for this client. Its unit can't
    # change later: monthly to hourly is a new enrollment.
    rate_id: int | None = None
    custom_rate: "CustomRateCreate | None" = None
    payer_id: int | None = None

    @model_validator(mode="after")
    def validate_dates(self):
        if self.started_at is not None and self.ended_at is not None and self.ended_at <= self.started_at:
            raise ValueError("ended_at must be after started_at")
        if (self.rate_id is None) == (self.custom_rate is None):
            raise ValueError("Send rate_id or custom_rate, not both")
        return self


class EnrollmentUpdate(_Input):
    """Dates only. A new rate is an enrollment rate row; a new unit is a new enrollment.
    No contact_id: an enrollment never moves to another person."""
    # Hourly / per session: required. Subscriptions: optional, and only until it begins; left out
    # means unchanged.
    started_at: AwareDatetime | None = None
    # Null means still enrolled. Subscriptions: leave out; only cancel sets it.
    ended_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_dates(self):
        if self.started_at is not None and self.ended_at is not None and self.ended_at <= self.started_at:
            raise ValueError("ended_at must be after started_at")
        return self


class ContactUpdate(_Input):
    first_name: str
    last_name: str
    email: str | None = None
    phone: str | None = None
    grade: int | None = None
    birthday: date | None = None


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    first_name: str
    last_name: str
    email: str | None = None
    phone: str | None = None
    grade: int | None = None
    birthday: date | None = None
    verified_at: datetime | None = None


RateName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RateCreate(_Input):
    name: RateName
    amount: float = Field(ge=0)
    unit: Literal["per_session", "per_hour", "per_month"]
    # Monthly only, and required for it.
    included_minutes: int | None = Field(default=None, ge=0)
    overage_amount: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_monthly_extras(self):
        has_both = self.included_minutes is not None and self.overage_amount is not None
        has_either = self.included_minutes is not None or self.overage_amount is not None
        if self.unit == "per_month" and not has_both:
            raise ValueError("A monthly rate needs included minutes and an overage amount")
        if self.unit != "per_month" and has_either:
            raise ValueError("Only monthly rates have included minutes or an overage amount")
        return self


class CustomRateCreate(RateCreate):
    """A one-off rate for one client, made inside an enrollment request (Stripe's `price_data`).
    Born archived, so it never shows in the list."""
    name: RateName = "Custom rate"


class RateUpdate(_Input):
    """Name only. A rate's amounts never change: a new amount is a new rate."""
    name: RateName


class RateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    amount: float
    unit: str
    included_minutes: int | None = None
    overage_amount: float | None = None
    archived_at: datetime | None = None


class EnrollmentRateCreate(_Input):
    """Move one or more enrollments to a rate from a date: one from the list, or a custom one."""
    enrollment_ids: list[int] = Field(min_length=1)
    rate_id: int | None = None
    custom_rate: CustomRateCreate | None = None
    effective_at: AwareDatetime

    @model_validator(mode="after")
    def validate_one_rate(self):
        if (self.rate_id is None) == (self.custom_rate is None):
            raise ValueError("Send rate_id or custom_rate, not both")
        return self


class EnrollmentRateResponse(BaseModel):
    """One row: this rate, from this date."""
    model_config = ConfigDict(from_attributes=True)

    id: int
    effective_from: datetime
    rate: RateResponse


class EnrollmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    contact_id: int
    started_at: datetime
    ended_at: datetime | None = None
    payer_id: int | None = None
    # Oldest first. Rows after the current one are scheduled changes.
    rates: list[EnrollmentRateResponse]

    @computed_field
    @property
    def current_rate(self) -> RateResponse:
        """The rate today: the latest row that has started. Before the enrollment starts, the first."""
        now = datetime.now(UTC)
        current = self.rates[0]
        # Walk oldest to newest, keeping the last row that has started
        for row in self.rates:
            if row.effective_from > now:
                break  # this row and every later one are still ahead
            current = row
        return current.rate


class ContactListResponse(ContactResponse):
    """A contact as the roster shows them.

    Roles aren't here: payer and attendee are held on a booking, not on a person, and counting them
    can't be done reliably anyway — an indefinite series' future occurrences have no rows yet. The
    filters answer "who is a student / a payer" instead, and the panel shows real booking history.
    """
    created: datetime
    # Nested so the client panel has everything in one fetch. Null for anyone not enrolled.
    enrollment: EnrollmentResponse | None = None


class ContactPagedResponse(BaseModel):
    """Page numbers, not a cursor: a name-ordered roster is jumped around and needs a total, which is
    exactly the random access a cursor gives up."""
    items: list[ContactListResponse]
    total: int


class ContactRelationshipsResponse(BaseModel):
    """Both directions of contact_managers for one person. Fetched only when their panel opens, so
    the roster stays one query."""
    manages: list[ContactResponse]
    managed_by: list[ContactResponse]


class _ContactBase(_Input):
    first_name: str
    last_name: str
    phone: str | None = None


class PayerInput(_ContactBase):
    """Whoever is responsible for the booking. Email is required because it's the key the contact is
    found by, not because of any intake rule."""
    email: str


class AttendeeInput(_ContactBase):
    """Whoever the session is for. Email optional: a child has none and is keyed by the manager link."""
    email: str | None = None


class LessonCreate(_Input):
    enrollment_id: int
    tutor_id: int
    date: date
    hrs: float | None = Field(default=None, ge=0)
    fee_override: float | None = Field(default=None, ge=0)
    tutor_pay_override: float | None = Field(default=None, ge=0)
    pay_status: bool = False
    notes: str | None = None


class LessonUpdate(_Input):
    date: date
    hrs: float | None = Field(default=None, ge=0)
    fee_override: float | None = Field(default=None, ge=0)
    tutor_pay_override: float | None = Field(default=None, ge=0)
    pay_status: bool
    notes: str | None = None


class LessonResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    enrollment_id: int
    tutor_id: int
    booking_id: int | None = None
    date: date
    hrs: float | None = None
    pay_status: bool
    notes: str | None = None
    fee: float
    tutor_payout: float
    is_fee_overridden: bool
    is_tutor_payout_overridden: bool


class CalendarEventCreate(_Input):
    tutor_id: int
    summary: str
    start: str
    end: str
    timezone: str


class CalendarEventResponse(BaseModel):
    id: str
    summary: str
    start: dict
    end: dict
    htmlLink: str | None = None


class ScheduleDayCreate(_Input):
    day_of_week: int = Field(ge=0, le=6)
    start_time: time
    end_time: time

    @model_validator(mode="after")
    def validate_times(self):
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be after start_time")
        return self


class ScheduleDayResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    day_of_week: int
    start_time: time
    end_time: time


class ScheduleCreate(_Input):
    tutor_id: int
    name: str
    is_default: bool = False
    days: list[ScheduleDayCreate] = Field(min_length=1)
    timezone: str | None = None  # redundant — always Settings.business_timezone; nullable pending refactor


class ScheduleUpdate(_Input):
    name: str
    is_default: bool = False
    timezone: str | None = None  # redundant — always Settings.business_timezone; nullable pending refactor
    days: list[ScheduleDayCreate] = Field(min_length=1)


class ScheduleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tutor_id: int
    name: str
    is_default: bool
    timezone: str | None = None  # redundant — always Settings.business_timezone; nullable pending refactor
    days: list[ScheduleDayResponse]


class BookingLinkAvailabilityCreate(_Input):
    booking_link_id: int
    tutor_id: int
    schedule_id: int


class BookingLinkAvailabilityResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    booking_link_id: int
    tutor_id: int
    schedule_id: int


class TutorAvailability(BaseModel):
    tutor_id: int
    schedule_id: int


_HEX_COLOR_PATTERN = r'^#[0-9a-fA-F]{6}$'


class BookingLinkStatusUpdate(_Input):
    """Pause and resume only. Archiving is DELETE — it's the irreversible "get rid of this" action,
    so it stays out of reach of a status write."""
    status: Literal["active", "paused"]


class BookingTypeCreate(_Input):
    label: str = Field(min_length=1, max_length=60)
    color: str | None = Field(default=None, pattern=_HEX_COLOR_PATTERN)


class BookingTypeUpdate(_Input):
    label: str = Field(min_length=1, max_length=60)
    color: str | None = Field(default=None, pattern=_HEX_COLOR_PATTERN)


class BookingTypeResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    label: str
    color: str | None = None


class BookingTypeUsage(BaseModel):
    """Counted on delete-click only, never on picker open. Split by referrer because the losses differ:
    a booking or series loses a label off a historical record, a link just needs a new type picked."""
    links: int
    bookings: int
    series: int


# Lowercase alphanumerics with single hyphens between — a slug goes straight into a URL, and the
# frontend's slugify is a convenience, not a guarantee.
_SLUG_PATTERN = r'^[a-z0-9]+(?:-[a-z0-9]+)*$'

# Matches the String(500) column. Bounded because it renders on the public booking page and into
# calendar invites; 500 is the common ceiling for a short description field (Stripe uses the same).
DESCRIPTION_MAX_LENGTH = 500

_VALID_MODES = ('blocked', 'auto', 'auto_window_block', 'auto_window_request', 'request', 'request_window')
_WINDOW_MODES = ('auto_window_block', 'auto_window_request', 'request_window')
# Series-level actions have no notice window, so the mode is already the verdict.
_SERIES_MODES = ('blocked', 'auto', 'request')

# policy fields moved directly onto BookingLink — CancellationPolicy schemas kept for reference
# class CancellationPolicyCreate(BaseModel):
#     name: str
#     description: str | None = None
#     cancel_mode: str
#     cancel_notice_minutes: int | None = None
#     reschedule_mode: str
#     reschedule_notice_minutes: int | None = None
#
#     @model_validator(mode="after")
#     def validate_modes(self):
#         if self.cancel_mode not in _VALID_MODES:
#             raise ValueError(f"cancel_mode must be one of {_VALID_MODES}")
#         if self.reschedule_mode not in _VALID_MODES:
#             raise ValueError(f"reschedule_mode must be one of {_VALID_MODES}")
#         return self
#
# class CancellationPolicyUpdate(BaseModel):
#     name: str
#     description: str | None = None
#     cancel_mode: str | None = None
#     cancel_notice_minutes: int | None = None
#     reschedule_mode: str | None = None
#     reschedule_notice_minutes: int | None = None
#
#     @model_validator(mode="after")
#     def validate_modes(self):
#         if self.cancel_mode is not None and self.cancel_mode not in _VALID_MODES:
#             raise ValueError(f"cancel_mode must be one of {_VALID_MODES}")
#         if self.reschedule_mode is not None and self.reschedule_mode not in _VALID_MODES:
#             raise ValueError(f"reschedule_mode must be one of {_VALID_MODES}")
#         return self
#
# class CancellationPolicyResponse(BaseModel):
#     model_config = ConfigDict(from_attributes=True)
#     id: int
#     name: str
#     description: str | None = None
#     cancel_mode: str
#     cancel_notice_minutes: int | None = None
#     reschedule_mode: str
#     reschedule_notice_minutes: int | None = None


def _validate_recurrence(count, expires_on, booker_can_set_recur_until, booker_can_set_count):
    if count is not None and expires_on is not None:
        raise ValueError("count and expires_on are mutually exclusive")
    if booker_can_set_recur_until and booker_can_set_count:
        raise ValueError("booker_can_set_recur_until and booker_can_set_count are mutually exclusive")
    if expires_on is not None and booker_can_set_recur_until:
        raise ValueError("booker_can_set_recur_until must be False when expires_on is set")
    if expires_on is not None and booker_can_set_count:
        raise ValueError("booker_can_set_count must be False when expires_on is set")
    if count is not None and booker_can_set_recur_until:
        raise ValueError("booker_can_set_recur_until must be False when count is set — that link ends on a count, not a date")
    if count is not None and count < 2:
        raise ValueError("count must be at least 2")
    if expires_on is not None and expires_on <= date.today():
        raise ValueError("expires_on must be in the future")


class BookingLinkCreate(_Input):
    slug: str = Field(pattern=_SLUG_PATTERN, max_length=100)
    booking_type_id: int | None = None
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX_LENGTH)
    recurring: bool = True
    # Narrowed to what generation is tested for — the DB CHECKs say the same thing, this just makes
    # it a 422 instead of an IntegrityError. Widen alongside models.FREQ_DAYS/SUPPORTED_INTERVALS.
    freq: Literal["WEEKLY"] = "WEEKLY"
    interval: Literal[1] = 1
    duration_minutes: int
    min_duration_minutes: int | None = None
    max_duration_minutes: int | None = None
    count: int | None = None
    expires_on: date | None = None
    booker_can_set_recur_until: bool = False
    booker_can_set_count: bool = False

    # What a booking costs when its attendee has no enrollment. Hourly or per session only.
    rate_id: int | None = None
    # 'auto' rather than None — the columns are NOT NULL, so there's no "unset" to fall back to.
    cancel_mode: str = 'auto'
    cancel_notice_minutes: int | None = None
    reschedule_mode: str = 'auto'
    reschedule_notice_minutes: int | None = None
    series_cancel_mode: str = 'auto'
    series_reschedule_mode: str = 'auto'

    buffer_minutes: int | None = None
    interval_minutes: int | None = None
    limit_duration_minutes: int | None = None
    limit_per_day: int | None = None
    limit_per_week: int | None = None
    limit_per_month: int | None = None
    limit_per_booker: int | None = None
    limit_future_bookings_days: int | None = None
    only_show_first_slot: bool | None = None

    availability: list[TutorAvailability] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_recurrence(self):
        _validate_recurrence(self.count, self.expires_on, self.booker_can_set_recur_until, self.booker_can_set_count)
        if self.cancel_mode not in _VALID_MODES:
            raise ValueError(f"cancel_mode must be one of {_VALID_MODES}")
        if self.reschedule_mode not in _VALID_MODES:
            raise ValueError(f"reschedule_mode must be one of {_VALID_MODES}")
        if self.series_cancel_mode not in _SERIES_MODES:
            raise ValueError(f"series_cancel_mode must be one of {_SERIES_MODES}")
        if self.series_reschedule_mode not in _SERIES_MODES:
            raise ValueError(f"series_reschedule_mode must be one of {_SERIES_MODES}")
        if self.cancel_mode in _WINDOW_MODES and not (self.cancel_notice_minutes and self.cancel_notice_minutes > 0):
            raise ValueError("cancel_notice_minutes must be > 0 when cancel_mode is a window mode")
        if self.reschedule_mode in _WINDOW_MODES and not (self.reschedule_notice_minutes and self.reschedule_notice_minutes > 0):
            raise ValueError("reschedule_notice_minutes must be > 0 when reschedule_mode is a window mode")
        return self


# same as Create — all fields are mutable
class BookingLinkUpdate(_Input):
    slug: str = Field(pattern=_SLUG_PATTERN, max_length=100)
    booking_type_id: int | None = None
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX_LENGTH)
    recurring: bool = True
    # Narrowed to what generation is tested for — the DB CHECKs say the same thing, this just makes
    # it a 422 instead of an IntegrityError. Widen alongside models.FREQ_DAYS/SUPPORTED_INTERVALS.
    freq: Literal["WEEKLY"] = "WEEKLY"
    interval: Literal[1] = 1
    duration_minutes: int
    min_duration_minutes: int | None = None
    max_duration_minutes: int | None = None
    count: int | None = None
    expires_on: date | None = None
    booker_can_set_recur_until: bool = False
    booker_can_set_count: bool = False

    # What a booking costs when its attendee has no enrollment. Hourly or per session only.
    rate_id: int | None = None
    cancel_mode: str
    cancel_notice_minutes: int | None = None
    reschedule_mode: str
    reschedule_notice_minutes: int | None = None
    series_cancel_mode: str
    series_reschedule_mode: str

    buffer_minutes: int | None = None
    interval_minutes: int | None = None
    limit_duration_minutes: int | None = None
    limit_per_day: int | None = None
    limit_per_week: int | None = None
    limit_per_month: int | None = None
    limit_per_booker: int | None = None
    limit_future_bookings_days: int | None = None
    only_show_first_slot: bool | None = None

    availability: list[TutorAvailability] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_recurrence(self):
        _validate_recurrence(self.count, self.expires_on, self.booker_can_set_recur_until, self.booker_can_set_count)
        if self.cancel_mode not in _VALID_MODES:
            raise ValueError(f"cancel_mode must be one of {_VALID_MODES}")
        if self.reschedule_mode not in _VALID_MODES:
            raise ValueError(f"reschedule_mode must be one of {_VALID_MODES}")
        if self.series_cancel_mode not in _SERIES_MODES:
            raise ValueError(f"series_cancel_mode must be one of {_SERIES_MODES}")
        if self.series_reschedule_mode not in _SERIES_MODES:
            raise ValueError(f"series_reschedule_mode must be one of {_SERIES_MODES}")
        if self.cancel_mode in _WINDOW_MODES and not (self.cancel_notice_minutes and self.cancel_notice_minutes > 0):
            raise ValueError("cancel_notice_minutes must be > 0 when cancel_mode is a window mode")
        if self.reschedule_mode in _WINDOW_MODES and not (self.reschedule_notice_minutes and self.reschedule_notice_minutes > 0):
            raise ValueError("reschedule_notice_minutes must be > 0 when reschedule_mode is a window mode")
        return self


class BookingLinkResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    slug: str
    booking_type_id: int | None = None
    status: str
    archived_at: datetime | None = None
    description: str | None = None
    recurring: bool
    freq: str
    interval: int

    duration_minutes: int
    min_duration_minutes: int | None = None
    max_duration_minutes: int | None = None
    count: int | None = None
    expires_on: date | None = None
    booker_can_set_recur_until: bool

    rate_id: int | None = None
    rate: RateResponse | None = None
    cancel_mode: str
    cancel_notice_minutes: int | None = None
    reschedule_mode: str
    reschedule_notice_minutes: int | None = None
    series_cancel_mode: str
    series_reschedule_mode: str

    buffer_minutes: int | None = None
    interval_minutes: int | None = None
    limit_duration_minutes: int | None = None
    limit_per_day: int | None = None
    limit_per_week: int | None = None
    limit_per_month: int | None = None
    limit_per_booker: int | None = None
    limit_future_bookings_days: int | None = None
    only_show_first_slot: bool | None = None

    availability: list[BookingLinkAvailabilityResponse] = []


_VALID_REQUEST_TYPES = ('cancel_occurrence', 'reschedule_occurrence', 'cancel_series', 'reschedule_series')
_RESCHEDULE_TYPES = ('reschedule_occurrence', 'reschedule_series')
_SERIES_TYPES = ('cancel_series', 'reschedule_series')


class BookingRequestCreate(_Input):
    type: str
    # exactly one of these must be provided — mirrors the DB constraint
    booking_id: int | None = None
    booking_series_id: int | None = None
    requested_start: AwareDatetime | None = None
    requested_end: AwareDatetime | None = None
    requested_tutor_id: int | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def validate_request(self):
        if self.type not in _VALID_REQUEST_TYPES:
            raise ValueError(f"type must be one of {_VALID_REQUEST_TYPES}")

        has_booking = self.booking_id is not None
        has_series = self.booking_series_id is not None
        if has_booking == has_series:  # both set or neither set
            raise ValueError("exactly one of booking_id or booking_series_id must be provided")

        series_type = self.type in _SERIES_TYPES
        if has_series and not series_type:
            raise ValueError("booking_series_id requires type 'cancel_series' or 'reschedule_series'")
        if has_booking and series_type:
            raise ValueError("booking_id requires type 'cancel_occurrence' or 'reschedule_occurrence'")

        if self.type in _RESCHEDULE_TYPES:
            if not self.requested_start or not self.requested_end or not self.requested_tutor_id:
                raise ValueError("requested_start, requested_end and requested_tutor_id are required for reschedule requests")
            if self.requested_end <= self.requested_start:
                raise ValueError("requested_end must be after requested_start")
        return self


class BookingRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    booking_id: int | None = None
    booking_series_id: int | None = None
    type: str
    status: str
    requested_start: datetime | None = None
    requested_end: datetime | None = None
    requested_tutor_id: int | None = None
    reason: str | None = None
    created_at: datetime


class BookingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(validation_alias="public_id")
    series_id: str | None = Field(default=None, validation_alias="series_public_id")
    # A virtual occurrence has no row, so it reports its series' timestamps — same as Google, where
    # every instance inherits the master's. A materialized one reports its own, unlike Google, since
    # we do edit individual occurrences and want to know when.
    created: datetime
    last_modified: datetime
    tutor_id: int
    booking_link_id: int
    booking_type_id: int | None = None
    payer: ContactResponse
    attendee: ContactResponse
    sms_opt_in: bool = False
    guest_reminder_phone: str | None = None
    start: datetime
    end: datetime
    status: str
    is_no_show: bool
    charge: float | None = None
    rescheduled_to: str | None = Field(default=None, validation_alias="rescheduled_to_public_id")
    rescheduled_from: str | None = Field(default=None, validation_alias="rescheduled_from_public_id")
    google_event_id: str
    cancel_mode: str
    cancel_notice_minutes: int | None = None
    reschedule_mode: str
    reschedule_notice_minutes: int | None = None
    # Set only by GET /bookings/?unbilled=true — what this session would bill if put on an invoice
    # now. None everywhere else; not a computed_field, since a virtual occurrence has no price/rate
    # relationship on the response to compute it from.
    would_bill: float | None = None

    # On the schema, not the model, so virtual occurrences get it too — they're built in memory and
    # never have a row to read a property off.
    @computed_field
    @property
    def cancel_action(self) -> str:
        return get_cancel_action(self, minutes_until(self.start))

    @computed_field
    @property
    def reschedule_action(self) -> str:
        return get_reschedule_action(self, minutes_until(self.start))

    request: BookingRequestResponse | None = None


class BookingSeriesResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(validation_alias="public_id")
    tutor_id: int
    booking_link_id: int
    booking_type_id: int | None = None
    payer: ContactResponse
    attendee: ContactResponse
    sms_opt_in: bool = False
    guest_reminder_phone: str | None = None
    created: datetime
    last_modified: datetime
    dtstart: datetime
    dtend: datetime
    status: str | None = None
    until: date | None = None
    rescheduled_to: str | None = Field(default=None, validation_alias="rescheduled_to_public_id")
    rescheduled_from: str | None = Field(default=None, validation_alias="rescheduled_from_public_id")
    # Not read from the ORM object (no such attribute exists there) - always set explicitly by the
    # router via is_series_active(series, db), which queries the series' occurrences.
    # See routers/bookings.py response-construction sites.
    is_active: bool | None = None
    google_event_id: str | None = None
    # The frozen policy itself, so an admin can edit it. The occurrence four are the template each
    # future occurrence copies; the series two govern acting on the series.
    cancel_mode: str
    cancel_notice_minutes: int | None = None
    reschedule_mode: str
    reschedule_notice_minutes: int | None = None
    series_cancel_mode: str
    series_reschedule_mode: str
    # Series modes carry no notice window, so the mode IS the verdict — aliased rather than computed,
    # so the frontend reads the same field name on a series as on a booking.
    cancel_action: str = Field(validation_alias="series_cancel_mode")
    reschedule_action: str = Field(validation_alias="series_reschedule_mode")

    request: BookingRequestResponse | None = None


class BookingCreate(_Input):
    tutor_id: int
    booking_link_id: int
    # Exact instants with a zone (the slot's own start/end); stored as UTC
    start: AwareDatetime
    end: AwareDatetime
    recur_until: date | None = None  # only honoured when booking_link.booker_can_set_recur_until=True
    recur_count: int | None = Field(default=None, ge=2)  # only honoured when booking_link.booker_can_set_count=True

    # Who is responsible for the booking, and who the session is for. Equal when someone books for
    # themselves, in which case the form omits attendee and the router points both FKs at the payer.
    payer: PayerInput
    attendee: AttendeeInput | None = None
    sms_opt_in: bool = False

    @model_validator(mode="after")
    def validate_times(self):
        self.start, self.end = self.start.astimezone(UTC), self.end.astimezone(UTC)
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if self.start < datetime.now(UTC):
            raise ValueError("start must be in the future")
        if self.recur_until is not None and self.recur_until < self.start.date():
            raise ValueError("recur_until must be on or after the booking start date")
        return self

    @model_validator(mode="after")
    def validate_attendee_distinct(self):
        """Booking for yourself is expressed by omitting the attendee, not by repeating the payer.

        An identical email is the same person outright. An identical name only conflicts when no
        email distinguishes them: same name, different email is a legitimate Jr./Sr.
        """
        if self.attendee is None:
            return self
        fold = lambda s: s.strip().lower()
        if self.attendee.email and fold(self.attendee.email) == fold(self.payer.email):
            raise ValueError("attendee email matches the payer's; omit attendee to book for yourself")
        same_name = (
            fold(self.attendee.first_name) == fold(self.payer.first_name)
            and fold(self.attendee.last_name) == fold(self.payer.last_name)
        )
        if same_name and not self.attendee.email:
            raise ValueError("attendee name matches the payer's; omit attendee to book for yourself")
        return self


# Plain-column updates. Everything here is a column write with at most a validation — no side
# effects, no new rows. Anything that creates a resource or runs a calendar saga gets its own route
# (see reschedule), so these never have to branch on which fields changed.
class BookingUpdate(_Input):
    booking_link_id: int         # which link's rules govern future reschedules; rejects archived
    booking_type_id: int | None = None  # null clears the kind label — it's optional
    # Frozen at creation, so this PUT is the only way they ever change.
    cancel_mode: str
    cancel_notice_minutes: int | None = None
    reschedule_mode: str
    reschedule_notice_minutes: int | None = None
    # Contact details are not here: they live on the Contact row and are edited through /contacts.
    # Editing them per booking would fork one person into a different record on every session.
    is_no_show: bool = False
    # Null bills this session normally; 0 is a deliberate freebie.
    charge: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_policy(self):
        if self.cancel_mode not in _VALID_MODES:
            raise ValueError(f"cancel_mode must be one of {_VALID_MODES}")
        if self.reschedule_mode not in _VALID_MODES:
            raise ValueError(f"reschedule_mode must be one of {_VALID_MODES}")
        if self.cancel_mode in _WINDOW_MODES and not (self.cancel_notice_minutes and self.cancel_notice_minutes > 0):
            raise ValueError("cancel_notice_minutes must be > 0 when cancel_mode is a window mode")
        if self.reschedule_mode in _WINDOW_MODES and not (self.reschedule_notice_minutes and self.reschedule_notice_minutes > 0):
            raise ValueError("reschedule_notice_minutes must be > 0 when reschedule_mode is a window mode")
        return self

class BookingSeriesUpdate(_Input):
    """The series equivalent of BookingUpdate, which a series never had — its bare PUT was the
    reschedule saga until that moved to POST .../reschedule. Excludes dtstart/dtend deliberately:
    moving a series creates a new row, so it can't be a PUT."""
    booking_link_id: int
    booking_type_id: int | None = None
    # The occurrence pair is the template each future occurrence copies; the series pair governs
    # acting on the series itself. Both frozen at creation, so this PUT is the only way they change.
    cancel_mode: str
    cancel_notice_minutes: int | None = None
    reschedule_mode: str
    reschedule_notice_minutes: int | None = None
    series_cancel_mode: str
    series_reschedule_mode: str

    @model_validator(mode="after")
    def validate_policy(self):
        if self.cancel_mode not in _VALID_MODES:
            raise ValueError(f"cancel_mode must be one of {_VALID_MODES}")
        if self.reschedule_mode not in _VALID_MODES:
            raise ValueError(f"reschedule_mode must be one of {_VALID_MODES}")
        if self.series_cancel_mode not in _SERIES_MODES:
            raise ValueError(f"series_cancel_mode must be one of {_SERIES_MODES}")
        if self.series_reschedule_mode not in _SERIES_MODES:
            raise ValueError(f"series_reschedule_mode must be one of {_SERIES_MODES}")
        if self.cancel_mode in _WINDOW_MODES and not (self.cancel_notice_minutes and self.cancel_notice_minutes > 0):
            raise ValueError("cancel_notice_minutes must be > 0 when cancel_mode is a window mode")
        if self.reschedule_mode in _WINDOW_MODES and not (self.reschedule_notice_minutes and self.reschedule_notice_minutes > 0):
            raise ValueError("reschedule_notice_minutes must be > 0 when reschedule_mode is a window mode")
        return self


class BookingReschedule(_Input):
    tutor_id: int
    # Exact instants with a zone; stored as UTC
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def validate_times(self):
        self.start, self.end = self.start.astimezone(UTC), self.end.astimezone(UTC)
        if self.end <= self.start:
            raise ValueError("end must be after start")
        if self.start < datetime.now(UTC):
            raise ValueError("start must be in the future")
        return self


class AvailableSlotResponse(BaseModel):
    tutor_id: int
    start: datetime
    end: datetime


class TutorFacetOption(BaseModel):
    id: int
    first_name: str
    last_name: str


class BookingLinkFacetOption(BaseModel):
    id: int
    slug: str


class BookingTypeFacetOption(BaseModel):
    id: int
    label: str
    color: str | None = None


class AttendeeFacetOption(BaseModel):
    id: int
    first_name: str
    last_name: str


class BookingFacets(BaseModel):
    tutors: list[TutorFacetOption]
    booking_links: list[BookingLinkFacetOption]
    booking_types: list[BookingTypeFacetOption]
    attendees: list[AttendeeFacetOption]


class BookingListResponse(BaseModel):
    items: list[BookingResponse]
    next_cursor: str | None
    facets: BookingFacets

class BookingPagedListResponse(BaseModel):
    items: list[BookingResponse]
    total: int | None
    has_more: bool
    page_size: int
    facets: BookingFacets


class BookingSeriesListResponse(BaseModel):
    items: list[BookingSeriesResponse]
    facets: BookingFacets


class BookingSeriesOccurrencesResponse(BaseModel):
    """Cursor-paginated occurrence list for one series."""
    items: list[BookingResponse]
    next_cursor: str | None

class CalendarInvoicesCreate(_Input):
    """Draft the calendar invoices for one cycle (the 1st to the end of a month). Every payer with
    something to bill, unless payer_ids narrows it. Also works on a cycle whose invoice was voided."""
    # Any moment in the cycle; worked out in business time. Mid-month is safest.
    cycle: AwareDatetime
    payer_ids: list[int] | None = None


class SubscriptionInvoiceCreate(_Input):
    """Draft one subscription cycle's invoice by hand. Same as the daily job, but also works on a
    cycle whose invoice was voided."""
    enrollment_id: int
    # Any moment in the cycle; the cycle is worked out from the enrollment's start.
    cycle: AwareDatetime


class AdHocInvoiceCreate(_Input):
    """An ad-hoc invoice for one payer: no cycle, just the sessions (refs) and invoice items picked."""
    payer_id: int
    booking_ids: list[str] = []
    item_ids: list[int] = []


class InvoiceStatusUpdate(_Input):
    """The document's own state. Payment is separate — see `InvoicePaymentUpdate`."""
    status: Literal["draft", "finalized", "void"]


class InvoicePaymentUpdate(_Input):
    """Money received, tracked independently of the document's state — a finalized invoice can sit
    unpaid for weeks, and this never touches `status`."""
    payment_status: Literal["unpaid", "paid"]


class BookingRefOnly(BaseModel):
    """Just enough of a Booking to name it. Lets an invoice line expose its booking's ref without
    pulling the whole BookingResponse (which needs policy, contacts and a computed verdict)."""
    model_config = ConfigDict(from_attributes=True)

    public_id: str


class InvoiceLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    # Frozen at generation, not read through the FKs below — a sent invoice says what was billed then.
    description: str
    amount: float
    adjustment_amount: float | None = None
    adjustment_percent: float | None = None
    enrollment_id: int | None = None
    booking_id: int | None = None
    invoice_item_id: int | None = None
    # The booking's ref, so the picker can send this line back as still-selected. Null once the
    # booking is gone (series cancel hard-deletes), same as booking_id.
    booking_row: BookingRefOnly | None = Field(default=None, validation_alias="booking", exclude=True)

    @computed_field
    @property
    def charged_amount(self) -> float:
        return line_charged_amount(self)

    @computed_field
    @property
    def booking_ref(self) -> str | None:
        return self.booking_row.public_id if self.booking_row else None


class DiffLine(BaseModel):
    """One side of a diff entry. line_id is null for a line that doesn't exist yet (new)."""
    line_id: int | None = None
    description: str
    amount: float
    booking_start: datetime | None = None
    booking_end: datetime | None = None


class DiffChange(BaseModel):
    line_id: int
    was: DiffLine
    now: DiffLine
    # Refresh re-snapshots the line, so a correction on it is dropped
    drops_adjustment: bool


class InvoiceDiffResponse(BaseModel):
    """How a draft differs from drafting it fresh now. Refresh applies all of it; finalize needs it
    empty."""
    changed: list[DiffChange] = []
    gone: list[DiffLine] = []
    new: list[DiffLine] = []
    is_clean: bool


class InvoiceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str = Field(validation_alias="public_id")
    payer_id: int
    # As billed once finalized; live while a draft.
    payer_name: str
    payer_email: str | None = None
    # Set on subscription invoices only.
    subscription_enrollment_id: int | None = None
    # UTC, half-open [start, end). Null on ad-hoc invoices.
    period_start: datetime | None = None
    period_end: datetime | None = None
    status: str
    payment_status: str
    number: str | None = None
    total: float
    sent_at: datetime | None = None
    paid_at: datetime | None = None
    created: datetime
    lines: list[InvoiceLineResponse] = []
    # Drafts only, and only on GET /invoices/{id} (too costly for the list)
    diff: InvoiceDiffResponse | None = None


class InvoiceRefreshResponse(BaseModel):
    invoice: InvoiceResponse
    # What Refresh changed, described against the old lines
    applied: InvoiceDiffResponse


class InvoicePagedResponse(BaseModel):
    items: list[InvoiceResponse]
    total: int


class InvoiceLineAdjustmentInput(_Input):
    """Sets or clears one line's correction. Exactly one of the two may be set; both null clears
    the adjustment entirely, reverting the line to its original amount."""
    adjustment_amount: float | None = None
    adjustment_percent: float | None = None

    @model_validator(mode="after")
    def _one_or_none(self):
        if self.adjustment_amount is not None and self.adjustment_percent is not None:
            raise ValueError("adjustment_amount and adjustment_percent are mutually exclusive")
        return self


class InvoiceCandidate(BaseModel):
    """One thing that could be added to an invoice. `label` is built here rather than on the client
    so the list and the generated line read the same way."""
    id: int
    label: str
    amount: float | None = None   # null when nothing prices it yet
    occurred_on: date | None = None   # null for an item, which is dateless
    is_future: bool = False


class InvoiceCandidatesResponse(BaseModel):
    bookings: list[InvoiceCandidate]
    items: list[InvoiceCandidate]


class InvoiceLinesUpdate(_Input):
    """The complete set of picked bookings (refs) and charges on a draft, not a delta. The
    subscription fee isn't part of it."""
    booking_ids: list[str]
    item_ids: list[int]


class InvoiceItemInput(_Input):
    """A charge with nothing to hang off — recorded now, billed whenever the next invoice for this
    payer is drawn up. A charge tied to a booking is booking.charge instead; see InvoiceItem's
    docstring in models.py."""
    payer_id: int
    # Who it's for. Omit for a payer-level fee.
    attendee_id: int | None = None
    description: str
    # Negative for a credit, so no ge=0 here.
    amount: float
    # Its date, UTC. Omit for now. Picks the period that bills it.
    issued_at: AwareDatetime | None = None


class InvoiceItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    payer_id: int
    attendee_id: int | None = None
    description: str
    amount: float
    issued_at: datetime
    created: datetime


class MissedCycle(BaseModel):
    """A subscription cycle that has started with no invoice."""
    enrollment_id: int
    cycle_start: datetime


class MissedResponse(BaseModel):
    """GET /invoices/missed. Two tabs: calendar and subscriptions; count is the badge."""
    calendar_sessions: list[BookingResponse]
    calendar_items: list[InvoiceItemResponse]
    subscription_sessions: list[BookingResponse]
    subscription_items: list[InvoiceItemResponse]
    cycles: list[MissedCycle]
    count: int
