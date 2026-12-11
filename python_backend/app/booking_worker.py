"""Runs a booking across several requests, holding one browser per session.

The provider flow cannot complete inside a single HTTP request: the patient has
to read an OTP from their own phone and type it into MediGuide. The browser is
owned by a worker thread that pauses at the OTP step and receives the code in
memory for one-time submission.

The driver is injected, which keeps the state machine testable without
contacting a provider.

Safety: the final submit is disabled unless OLADOC_SUBMIT_MODE=live. With it
disabled the flow runs all the way to the submit step and then stops with
SUBMIT_DISABLED - it never reports a confirmation that did not happen.

The OTP is never stored on the session, never written to the record and never
logged. It lives only in memory for the moment it is typed into the provider's
own page.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import Any, Callable, Dict, List, Optional, Protocol

from . import booking_session as bs
from . import doctor_identity as identity
from . import flow_log

logger = logging.getLogger(__name__)

OTP_WAIT_SECONDS = int(os.getenv("OLADOC_OTP_WAIT_SECONDS", "300"))
STEP_TIMEOUT_SECONDS = 120


class SubmitDisabled(RuntimeError):
    code = "SUBMIT_DISABLED"


class DoctorMismatch(RuntimeError):
    code = "DOCTOR_IDENTITY_MISMATCH"


class HumanVerificationRequired(RuntimeError):
    code = "HUMAN_VERIFICATION_REQUIRED"


def submit_enabled() -> bool:
    """Real submission is opt-in, so a test run can never create a real booking."""
    return os.getenv("OLADOC_SUBMIT_MODE", "disabled").strip().lower() == "live"


class BookingDriver(Protocol):
    """What the worker needs from a provider. Implemented for Oladoc, stubbed in tests."""

    def open_and_verify(self, doctor: Dict[str, Any]) -> Dict[str, Any]: ...
    def select_slot(self, date: str, time_label: str) -> bool: ...
    def selected_slot_is_available(self, date: str, time_label: str) -> bool: ...
    def next_available_slot(self, date: str, time_label: str) -> Dict[str, Any]: ...
    def human_verification_required(self) -> bool: ...
    def fill_patient(self, patient: Dict[str, Any]) -> Dict[str, Any]: ...
    def required_patient_fields_missing(self) -> bool: ...
    def otp_required(self) -> bool: ...
    def submit_otp(self, code: str) -> bool: ...
    def submit_booking(self) -> Dict[str, Any]: ...
    def close(self) -> None: ...


def _minutes_of_day(label: str) -> Optional[int]:
    """Minutes since midnight for a written time, or None if unreadable.

    Oladoc publishes "06:00 PM" while MediGuide may hold "18:00" for the same
    slot. Comparing the written form makes those two look like different times
    and the booking stops on a slot that is in fact available, so both sides are
    reduced to a number before they are compared.
    """
    text = str(label or "").strip().upper().replace(".", "")
    match = re.match(r"^(\d{1,2}):(\d{2})\s*(AM|PM)?$", text)
    if not match:
        return None
    hour, minute, meridiem = int(match.group(1)), int(match.group(2)), match.group(3)
    if minute > 59:
        return None
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem == "PM" else 0)
    elif not 0 <= hour <= 23:
        return None
    return hour * 60 + minute


class OladocDriver:
    """Drives the real Oladoc booking page with Playwright."""

    def __init__(self, booking_url: str = ""):
        self.booking_url = booking_url
        # When no URL is known yet the worker resolves the clinic first.
        self.needs_clinic = not booking_url
        self._stack = None
        self.page = None
        self._doctor: Dict[str, Any] = {}
        self.headless = os.getenv("OLADOC_BOOKING_HEADLESS", "true").strip().lower() not in {"0", "false", "no", "off"}

    def _start(self):
        from contextlib import ExitStack

        from .oladoc_provider import browser_page

        self._stack = ExitStack()
        # The browser runs on the server (including Render), not on the
        # patient's device, so it must be headless. OTP is entered in MediGuide
        # and handed to this worker; CAPTCHA or other provider challenges must
        # remain a manual provider-side step.
        self.page = self._stack.enter_context(browser_page(headless=self.headless))

    def open_and_verify(self, doctor: Dict[str, Any]) -> Dict[str, Any]:
        if self.page is None:
            self._start()
        self._doctor = dict(doctor)
        self.page.goto(self.booking_url, wait_until="domcontentloaded", timeout=60000)
        try:
            self.page.wait_for_selector(".slot-date", state="attached", timeout=25000)
        except Exception:
            pass

        observed_id = identity.provider_doctor_id_from_url(self.page.url) or ""
        name = ""
        for selector in ("h1", "h2"):
            try:
                locator = self.page.locator(selector).first
                if locator.count():
                    name = (locator.inner_text(timeout=4000) or "").strip()
                    break
            except Exception:
                continue

        observed = {
            "doctor_name": name,
            "normalized_name": identity.normalize_name(name),
            "provider_doctor_id": observed_id,
            "oladoc_profile_url": self.page.url,
        }
        result = identity.verify_identity(doctor, observed)
        if not result["match"]:
            raise DoctorMismatch(
                "The booking provider is showing a different doctor than the one selected: "
                + "; ".join(result["reasons"])
            )
        return observed

    # The provider's own time-slot container. Kept sharp and clickable while
    # the rest of the page is dimmed, so the patient's eye lands on the choice
    # they still have to make.
    TIME_BOX_SELECTOR = "#doctor-time-slots"

    def select_slot(self, date: str, time_label: str) -> bool:
        """Pick the patient's date, then their time, on the provider's page.

        The date and the time are treated the same way: find the provider's own
        control for the value the patient chose and click it, so the page ends
        up showing exactly what MediGuide recorded.
        """
        from .oladoc_provider import ISO_DATE_RE, _activate_date

        chips = self.page.locator(".slot-date")
        date_index = next(
            (
                index for index in range(chips.count())
                if date in ISO_DATE_RE.findall(chips.nth(index).get_attribute("class") or "")
            ),
            None,
        )
        if date_index is None or not _activate_date(self.page, date_index, date):
            return False

        # Draw the eye to the time box before trying to pick a time, so if the
        # exact minute is gone the patient is already looking at the choice.
        self.focus_time_selection()

        wanted = _minutes_of_day(time_label)
        timings = self.page.locator(".timing:visible")
        for index in range(timings.count()):
            text = (timings.nth(index).inner_text(timeout=1500) or "").strip()
            # Oladoc publishes "06:00 PM" while MediGuide may hold "18:00".
            # Compare the actual time, not how it happens to be written.
            if text.upper() == str(time_label).upper() or (
                wanted is not None and _minutes_of_day(text) == wanted
            ):
                try:
                    timings.nth(index).scroll_into_view_if_needed(timeout=8000)
                    timings.nth(index).click(timeout=15000)
                    self.clear_focus()
                    return True
                except Exception:
                    self.clear_focus()
                    return False
        self.clear_focus()
        return False

    def selected_slot_is_available(self, date: str, time_label: str) -> bool:
        if self.page is None:
            return False
        try:
            active_dates = self.page.locator(".slot-date.active")
            if active_dates.count() != 1:
                return False
            active_class = active_dates.first.get_attribute("class") or ""
            if date not in re.findall(r"\d{4}-\d{2}-\d{2}", active_class):
                return False
            wanted = _minutes_of_day(time_label)
            if wanted is None:
                return False
            timings = self.page.locator(".timing:visible")
            return any(
                _minutes_of_day(timings.nth(index).inner_text(timeout=1500) or "") == wanted
                for index in range(timings.count())
            )
        except Exception:
            logger.info("Could not verify the selected Oladoc slot is still visible", exc_info=True)
            return False

    def next_available_slot(self, date: str, time_label: str) -> Dict[str, Any]:
        if self.page is None:
            return {}

        from .oladoc_provider import ISO_DATE_RE, _activate_date, _read_slots_for_active_date

        chips = self.page.locator(".slot-date")
        dates = []
        current_index = None
        for index in range(chips.count()):
            classes = chips.nth(index).get_attribute("class") or ""
            matches = ISO_DATE_RE.findall(classes)
            if not matches:
                continue
            chip_date = matches[0]
            dates.append((chip_date, index))
            if chip_date == date:
                current_index = index

        clinic_match = re.search(r"/appointment/(\d+)/", str(self.page.url))
        clinic_id = clinic_match.group(1) if clinic_match else ""
        provider_id = str(self._doctor.get("provider_doctor_id") or "")
        if not clinic_id or not provider_id:
            return {}

        def result_for(candidate_date: str, labels: List[str]) -> Dict[str, Any]:
            times = sorted(
                ((minutes, label) for label in labels
                 if (minutes := _minutes_of_day(label)) is not None),
                key=lambda item: item[0],
            )
            if not times:
                return {}
            minutes, label = times[0]
            requested_minutes = _minutes_of_day(time_label)
            if candidate_date == date and requested_minutes is not None:
                times = [item for item in times if item[0] > requested_minutes]
                if not times:
                    return {}
                minutes, label = times[0]
            time_24 = f"{minutes // 60:02d}:{minutes % 60:02d}"
            return {
                "date": candidate_date,
                "timeLabel": label,
                "time24": time_24,
                "clinicId": clinic_id,
                "slotId": f"{provider_id}:{clinic_id}:{candidate_date}:{time_24}",
            }

        if current_index is not None and _activate_date(self.page, current_index, date):
            same_day = result_for(date, _read_slots_for_active_date(self.page))
            if same_day:
                return same_day

        for candidate_date, index in sorted(dates):
            if candidate_date <= date:
                continue
            if not _activate_date(self.page, index, candidate_date):
                continue
            alternative = result_for(
                candidate_date, _read_slots_for_active_date(self.page)
            )
            if alternative:
                return alternative
        return {}

    def focus_time_selection(self) -> bool:
        """Dim the provider page except its time picker.

        Purely visual: the overlay never swallows clicks, because the patient
        may still need to reach a cookie banner, a CAPTCHA or an OTP field on
        the same page. Blocking those to make a point about focus would break
        the booking.
        """
        if self.page is None:
            return False
        try:
            return bool(self.page.evaluate(
                """(sel) => {
                    if (document.getElementById('mediguide-focus')) return true;
                    const box = document.querySelector(sel);
                    if (!box) return false;

                    const veil = document.createElement('div');
                    veil.id = 'mediguide-focus';
                    veil.style.cssText = [
                      'position:fixed', 'inset:0', 'z-index:2147483000',
                      'pointer-events:none',
                      'backdrop-filter:blur(2.5px) sepia(0.55) contrast(0.9) brightness(0.92)',
                      '-webkit-backdrop-filter:blur(2.5px) sepia(0.55) contrast(0.9) brightness(0.92)',
                      'background:rgba(58,42,24,0.18)'
                    ].join(';');
                    document.body.appendChild(veil);

                    // Lift the time picker above the veil so it stays sharp and
                    // clickable, and remember what to restore.
                    box.dataset.mediguidePrev = JSON.stringify({
                      position: box.style.position, zIndex: box.style.zIndex,
                      boxShadow: box.style.boxShadow, borderRadius: box.style.borderRadius,
                      background: box.style.background
                    });
                    box.style.position = 'relative';
                    box.style.zIndex = '2147483001';
                    box.style.background = '#fff';
                    box.style.borderRadius = '14px';
                    box.style.boxShadow = '0 0 0 3px rgba(15,122,99,.55), 0 18px 50px rgba(0,0,0,.28)';
                    box.scrollIntoView({block: 'center'});
                    return true;
                }""",
                self.TIME_BOX_SELECTOR,
            ))
        except Exception:
            logger.debug("Could not apply the time-focus effect", exc_info=True)
            return False

    def clear_focus(self) -> None:
        """Undo focus_time_selection once the time is settled."""
        if self.page is None:
            return
        try:
            self.page.evaluate(
                """(sel) => {
                    const veil = document.getElementById('mediguide-focus');
                    if (veil) veil.remove();
                    const box = document.querySelector(sel);
                    if (box && box.dataset.mediguidePrev) {
                        const prev = JSON.parse(box.dataset.mediguidePrev);
                        Object.assign(box.style, prev);
                        delete box.dataset.mediguidePrev;
                    }
                }""",
                self.TIME_BOX_SELECTOR,
            )
        except Exception:
            logger.debug("Could not clear the time-focus effect", exc_info=True)

    # Only visible inputs are candidates, and each attempt is short. A real
    # provider page carries many hidden inputs that match these names; waiting
    # the default timeout on each one would stall the whole booking.
    PATIENT_FIELDS = {
        "name": ["input[autocomplete='name']:visible", "input[name*='name' i]:visible", "input[id*='name' i]:visible", "input[placeholder*='full name' i]:visible", "#patient_name:visible"],
        "email": ["input[autocomplete='email']:visible", "input[type='email']:visible", "input[name*='email' i]:visible"],
        "phone": ["input[autocomplete='tel']:visible", "input[type='tel']:visible", "input[name*='phone' i]:visible",
                  "input[name*='mobile' i]:visible", "input[inputmode='tel']:visible"],
    }
    FILL_TIMEOUT_MS = 4000

    def _fill(self, selectors, value: str) -> bool:
        for selector in selectors:
            try:
                locator = self.page.locator(selector).first
                if locator.count() == 0:
                    continue
                locator.fill(str(value), timeout=self.FILL_TIMEOUT_MS)
                return True
            except Exception:
                continue
        return False

    def fill_patient(self, patient: Dict[str, Any]) -> Dict[str, Any]:
        """Fill everything the provider legitimately needs from the account.

        OTP and verification inputs are never touched - they are not in the map.
        """
        values = {
            "name": patient.get("fullName", ""),
            "email": patient.get("email", ""),
            "phone": patient.get("phone", ""),
        }
        return {
            field: self._fill(self.PATIENT_FIELDS[field], value)
            for field, value in values.items() if value
        }

    def required_patient_fields_missing(self) -> bool:
        return bool(self.page.evaluate(
            """() => Array.from(document.querySelectorAll(
                'input[required], select[required], textarea[required], [aria-required="true"]'
            )).some(el => {
                if (!el.getClientRects().length || getComputedStyle(el).visibility !== 'visible') return false;
                const identity = [el.name, el.id, el.placeholder, el.autocomplete].join(' ').toLowerCase();
                if (/otp|one.time|verification|captcha|turnstile/.test(identity)) return false;
                if (el.type === 'checkbox' || el.type === 'radio') return !el.checked;
                return !String(el.value || '').trim();
            })"""
        ))

    def human_verification_required(self) -> bool:
        if self.page is None:
            return False
        for selector in (
            "iframe[src*='recaptcha' i]:visible",
            "iframe[src*='hcaptcha' i]:visible",
            ".g-recaptcha:visible",
            ".h-captcha:visible",
            "[data-sitekey]:visible",
            "input[name*='turnstile' i]:visible",
        ):
            try:
                if self.page.locator(selector).count():
                    return True
            except Exception:
                continue
        try:
            text = self.page.locator("body").inner_text(timeout=8000).lower()
        except Exception:
            return False
        return any(
            phrase in text for phrase in
            ("verify you are human", "complete the captcha", "security check")
        )

    def otp_required(self) -> bool:
        for selector in (
            "input[autocomplete='one-time-code']:visible",
            "input[name*='otp' i]:visible",
            "input[id*='otp' i]:visible",
            "input[name*='code' i]:visible",
            "input[inputmode='numeric']:visible",
        ):
            try:
                if self.page.locator(selector).count():
                    return True
            except Exception:
                continue
        try:
            body = (self.page.locator("body").inner_text(timeout=8000) or "").lower()
        except Exception:
            return False
        return any(m in body for m in ("otp", "one-time password", "verification code", "verify your number"))

    def submit_otp(self, code: str) -> bool:
        """Verify the patient's code on Oladoc without touching final booking."""
        inputs = (
            "input[autocomplete='one-time-code']:visible",
            "input[name*='otp' i]:visible",
            "input[id*='otp' i]:visible",
            "input[name*='code' i]:visible",
            "input[inputmode='numeric']:visible",
        )
        field = None
        for selector in inputs:
            try:
                locator = self.page.locator(selector).first
                if locator.count():
                    field = locator
                    break
            except Exception:
                continue
        if field is None:
            return False
        try:
            field.fill(str(code), timeout=self.FILL_TIMEOUT_MS)
            verify = None
            for label in ("Verify code", "Verify OTP", "Verify", "Verify phone", "Continue"):
                locator = self.page.get_by_role(
                    "button", name=re.compile(rf"^{re.escape(label)}$", re.IGNORECASE)
                )
                if locator.count():
                    verify = locator.first
                    break
            if verify is None:
                return False
            verify.click(timeout=15000)
            self.page.wait_for_function(
                """() => !Array.from(document.querySelectorAll(
                    "input[autocomplete='one-time-code'], input[name*='otp' i], "
                    "input[id*='otp' i], input[name*='code' i], input[inputmode='numeric']"
                )).some(el => el.getClientRects().length > 0
                    && getComputedStyle(el).visibility === 'visible')""",
                timeout=20000,
            )
            return True
        except Exception:
            return False

    def submit_booking(self) -> Dict[str, Any]:
        if not submit_enabled():
            raise SubmitDisabled(
                "Final submission to the provider is disabled. Set OLADOC_SUBMIT_MODE=live to enable it."
            )
        if self.human_verification_required():
            raise RuntimeError("HUMAN_VERIFICATION_REQUIRED")
        from .playwright_booking import _click_first_matching

        if not _click_first_matching(self.page, [
            "button:has-text('Confirm Booking')", "button:has-text('Confirm')",
            "button:has-text('Book Appointment')", "button:has-text('Complete Booking')",
        ]):
            raise RuntimeError("The provider did not present a final confirmation control.")
        self.page.wait_for_timeout(4000)
        if self.human_verification_required():
            raise HumanVerificationRequired(
                "Oladoc requires a human verification before it can continue."
            )
        body = (self.page.locator("body").inner_text(timeout=10000) or "")
        lower_body = body.lower()
        confirmation_markers = (
            "booking confirmed",
            "appointment confirmed",
            "booking successful",
            "appointment booked successfully",
            "thank you for booking",
        )
        rejection_markers = (
            "not confirmed",
            "could not be confirmed",
            "unable to confirm",
            "verification required",
        )
        confirmed = (
            any(marker in lower_body for marker in confirmation_markers)
            and not any(marker in lower_body for marker in rejection_markers)
        )
        reference = ""
        match = re.search(
            r"\b(?:booking|appointment)\s*(?:id|no\.?|number|reference|ref)"
            r"\s*[:#-]?\s*([A-Z0-9-]{4,24})\b"
            r"|\b(?:reference|ref(?:erence)?)\s*(?:id|no\.?|number)?"
            r"\s*[:#-]\s*([A-Z0-9-]{4,24})\b",
            body,
            re.I,
        )
        if match:
            reference = match.group(1) or match.group(2)
        return {"confirmed": confirmed, "providerAppointmentId": reference, "url": self.page.url}

    def close(self) -> None:
        if self._stack is not None:
            try:
                self._stack.close()
            finally:
                self._stack, self.page, self._doctor = None, None, {}


class _Worker:
    def __init__(self, session_id: str, driver: BookingDriver):
        self.session_id = session_id
        self.driver = driver
        self.otp_event = threading.Event()
        self._otp_code: Optional[str] = None
        self.thread: Optional[threading.Thread] = None

    def provide_otp(self, code: str) -> None:
        self._otp_code = str(code)
        self.otp_event.set()

    def take_otp(self) -> Optional[str]:
        """Read the code once and immediately forget it."""
        code, self._otp_code = self._otp_code, None
        return code


_workers: Dict[str, _Worker] = {}
_workers_lock = threading.Lock()


def _run(worker: _Worker, doctor: Dict[str, Any], date: str, time_label: str, patient: Dict[str, Any],
         on_confirmed: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
    session_id = worker.session_id
    try:
        # Resolving the clinic needs a live page load, so it happens here rather
        # than in the request that started the booking.
        if getattr(worker.driver, "needs_clinic", False):
            from . import oladoc_provider

            session = bs.registry.get(session_id) or {}
            requested_clinic_id = str(session.get("clinicId") or "")
            if not requested_clinic_id:
                bs.registry.fail(session_id, "CLINIC_REQUIRED")
                return
            clinics = oladoc_provider.get_doctor_clinics(doctor)
            physical = [c for c in clinics if not c.get("isVideo")] or clinics
            chosen = next(
                (clinic for clinic in physical
                 if str(clinic.get("clinicId") or "") == requested_clinic_id),
                None,
            )
            if not chosen:
                bs.registry.fail(session_id, "CLINIC_NO_LONGER_AVAILABLE")
                return
            worker.driver.booking_url = chosen["bookingUrl"]
            bs.registry.update(
                session_id,
                clinicName=chosen["name"],
                providerBookingUrl=chosen["bookingUrl"],
            )
            checklist = dict(bs.registry.get(session_id).get("checklist") or {})
            if not checklist.get("clinicName"):
                checklist["clinicName"] = chosen["name"]
                bs.registry.update(session_id, checklist=checklist)

        worker.driver.open_and_verify(doctor)
        bs.registry.transition(session_id, bs.DOCTOR_VERIFIED)

        if not worker.driver.select_slot(date, time_label):
            _record_unavailable_slot(worker, date, time_label)
            return

        bs.registry.transition(session_id, bs.SLOT_SELECTED)

        if worker.driver.human_verification_required():
            bs.registry.fail(session_id, "HUMAN_VERIFICATION_REQUIRED")
            return

        if worker.driver.otp_required():
            bs.registry.transition(session_id, bs.OTP_REQUIRED)
            flow_log.event("OTP_REQUIRED", booking_session_id=session_id)
            if not worker.otp_event.wait(timeout=OTP_WAIT_SECONDS):
                bs.registry.fail(session_id, "OTP_TIMEOUT")
                return
            code = worker.take_otp()
            if not code or not worker.driver.submit_otp(code):
                bs.registry.fail(session_id, "OTP_REJECTED")
                return
            del code  # not retained anywhere
            bs.registry.transition(session_id, bs.OTP_VERIFIED)
            flow_log.event("OTP_ACCEPTED", booking_session_id=session_id)

        if worker.driver.human_verification_required():
            bs.registry.fail(session_id, "HUMAN_VERIFICATION_REQUIRED")
            return

        # Some providers expose patient fields only after the OTP login step.
        try:
            filled = worker.driver.fill_patient(patient) or {}
        except Exception as exc:
            logger.warning("Autofill failed on the provider page: %s", exc)
            filled = {}
        bs.registry.update(session_id, autofill=dict(filled), autofillAttempted=True)
        flow_log.event(
            "PROVIDER_AUTOFILL",
            booking_session_id=session_id,
            filled=[k for k, value in filled.items() if value],
            not_filled=[k for k, value in filled.items() if not value],
        )
        if worker.driver.required_patient_fields_missing():
            bs.registry.fail(session_id, "PATIENT_DETAILS_REQUIRED")
            return
        bs.registry.transition(session_id, bs.PATIENT_DETAILS_FILLED)

        if not worker.driver.selected_slot_is_available(date, time_label):
            _record_unavailable_slot(worker, date, time_label)
            return
        if worker.driver.human_verification_required():
            bs.registry.fail(session_id, "HUMAN_VERIFICATION_REQUIRED")
            return

        bs.registry.transition(session_id, bs.BOOKING_SUBMITTED)
        outcome = worker.driver.submit_booking()
        if not outcome.get("confirmed"):
            bs.registry.fail(session_id, "PROVIDER_DID_NOT_CONFIRM")
            return

        session = bs.registry.transition(
            session_id, bs.CONFIRMED,
            providerAppointmentId=str(outcome.get("providerAppointmentId", "")),
        )
        if on_confirmed:
            on_confirmed(session)
    except DoctorMismatch as exc:
        logger.warning("Booking stopped on identity mismatch: %s", exc)
        bs.registry.fail(session_id, "DOCTOR_IDENTITY_MISMATCH")
    except HumanVerificationRequired as exc:
        logger.info("Booking paused for provider human verification: %s", exc)
        bs.registry.fail(session_id, "HUMAN_VERIFICATION_REQUIRED")
    except SubmitDisabled as exc:
        logger.info("Booking reached submit with submission disabled: %s", exc)
        bs.registry.fail(session_id, "SUBMIT_DISABLED")
    except Exception as exc:
        logger.warning("Booking session %s failed: %s", session_id, exc, exc_info=True)
        error_name = type(exc).__name__
        error_code = "PROVIDER_BROWSER_CLOSED" if error_name == "TargetClosedError" else f"PROVIDER_ERROR:{error_name}"
        bs.registry.fail(session_id, error_code)
    finally:
        # Headless deployments hand OTP through MediGuide, so there is no
        # provider window for the patient to finish in after the worker exits.
        # Keep the old visible-browser handoff only for an explicitly headed
        # local run.
        session_now = bs.registry.get(session_id) or {}
        state = session_now.get("state", "")
        error = str(session_now.get("error", ""))
        close_now = (
            bool(getattr(worker.driver, "headless", False))
            or
            state == bs.CONFIRMED
            or error == "DOCTOR_IDENTITY_MISMATCH"
            or error.startswith("PROVIDER_ERROR:")
            or error == "SESSION_EXPIRED"
        )
        if close_now:
            try:
                worker.driver.close()
            except Exception:
                logger.debug("Driver close failed", exc_info=True)
            with _workers_lock:
                _workers.pop(session_id, None)
        else:
            bs.registry.update(session_id, providerWindowOpen=True)
            flow_log.event("PROVIDER_WINDOW_LEFT_OPEN", booking_session_id=session_id, state=state)
            _schedule_window_close(session_id)


PATIENT_WINDOW_SECONDS = int(os.getenv("OLADOC_PATIENT_WINDOW_SECONDS", "900") or 900)


def _schedule_window_close(session_id: str) -> None:
    """Close a hand-off window eventually, so browsers cannot leak.

    The patient gets a long but bounded time to finish on Oladoc. Answering the
    "did it get booked?" question closes it sooner, via close_window().
    """
    def reap() -> None:
        with _workers_lock:
            worker = _workers.get(session_id)
        if worker is None:
            return
        try:
            worker.driver.close()
        except Exception:
            logger.debug("Timed window close failed", exc_info=True)
        with _workers_lock:
            _workers.pop(session_id, None)
        bs.registry.update(session_id, providerWindowOpen=False)
        flow_log.event("PROVIDER_WINDOW_TIMED_OUT", booking_session_id=session_id)

    timer = threading.Timer(PATIENT_WINDOW_SECONDS, reap)
    timer.daemon = True
    timer.start()


def close_window(session_id: str) -> bool:
    """Close the provider window for a session, if one is still open.

    Called when the patient tells us what happened: at that point they are done
    with the provider's page.
    """
    with _workers_lock:
        worker = _workers.get(session_id)
    if worker is None:
        return False
    try:
        worker.driver.close()
    except Exception:
        logger.debug("Driver close failed", exc_info=True)
    with _workers_lock:
        _workers.pop(session_id, None)
    bs.registry.update(session_id, providerWindowOpen=False)
    flow_log.event("PROVIDER_WINDOW_CLOSED", booking_session_id=session_id)
    return True


def start_booking(
    *,
    session: Dict[str, Any],
    doctor: Dict[str, Any],
    patient: Dict[str, Any],
    booking_url: str,
    driver: Optional[BookingDriver] = None,
    on_confirmed: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> None:
    """Begin the provider flow for an existing booking session."""
    session_id = session["bookingSessionId"]
    worker = _Worker(session_id, driver or OladocDriver(booking_url))
    with _workers_lock:
        _workers[session_id] = worker
    thread = threading.Thread(
        target=_run,
        args=(worker, doctor, session["date"], session["slotLabel"], patient, on_confirmed),
        name=f"booking-{session_id}",
        daemon=True,
    )
    worker.thread = thread
    thread.start()


def provide_otp(session_id: str, code: str) -> bool:
    """Hand the patient's code to the waiting worker."""
    with _workers_lock:
        worker = _workers.get(session_id)
    if worker is None:
        return False
    worker.provide_otp(code)
    return True


def _record_unavailable_slot(worker: _Worker, date: str, time_label: str) -> None:
    session_id = worker.session_id
    session = bs.registry.get(session_id) or {}
    updates = {"alternativeSearchPending": True}
    if not session.get("autofillAttempted"):
        updates.update(
            autofill={"date": False, "time": False},
            autofillAttempted=True,
        )
    bs.registry.update(session_id, **updates)
    bs.registry.fail(session_id, "SLOT_NO_LONGER_AVAILABLE")
    try:
        alternative = worker.driver.next_available_slot(date, time_label)
        if alternative:
            bs.registry.update(session_id, alternativeSlot=alternative)
    except Exception:
        logger.warning("Could not read the next live Oladoc slot", exc_info=True)
    finally:
        bs.registry.update(session_id, alternativeSearchPending=False)


def is_running(session_id: str) -> bool:
    with _workers_lock:
        worker = _workers.get(session_id)
    return bool(worker and worker.thread and worker.thread.is_alive())
