from __future__ import annotations

import os

from python_backend.app.playwright_booking import _click_first_matching, _fill_first_available
from python_backend.app.booking_worker import OladocDriver


def test_click_first_matching_prefers_pay_at_clinic_text():
    class FakeLocator:
        def __init__(self):
            self.count_calls = 0

        def count(self):
            self.count_calls += 1
            return 1

        def click(self, timeout=0):
            return None

    class FakePage:
        def locator(self, selector):
            return FakeLocator()

        def get_by_role(self, role, name):
            class FakeRoleLocator:
                def __init__(self):
                    self.count_calls = 0

                def count(self):
                    self.count_calls += 1
                    return 1

                def first(self):
                    class FakeFirst:
                        def click(self, timeout=15000):
                            return None

                    return FakeFirst()

            return FakeRoleLocator()

    fake_page = FakePage()
    assert _click_first_matching(fake_page, [
        "button:has-text('Pay at clinic')",
        "button:has-text('Pay online')",
        "button:has-text('Book appointment')",
    ]) is True


def test_fill_first_available_ignores_patient_verification_selectors():
    class FakeLocator:
        def __init__(self):
            self.calls = []

        def count(self):
            return 1

        def fill(self, text):
            self.calls.append(text)

        def select_option(self, text):
            self.calls.append(text)

    class FakePage:
        def locator(self, selector):
            return FakeLocator()

    result = _fill_first_available(FakePage(), ["input[name*='otp' i]", "input[name*='date' i]"], "2026-09-20")
    assert result is True


class FakeSlotPage:
    def __init__(self, schedules):
        self.schedules = schedules
        self.active_date = next(iter(schedules))
        self.selected = []
        self.url = "https://oladoc.com/appointment/3394/3637096"

    @property
    def current_times(self):
        return self.schedules.get(self.active_date, [])

    def locator(self, selector):
        return FakeSlotLocator(self, selector)

    def evaluate(self, script, *args):
        if ".timing" in script:
            return list(self.current_times)
        return True

    def wait_for_function(self, script, *, arg=None, timeout=0):
        index, requested_date = arg
        dates = list(self.schedules)
        assert dates[index] == requested_date == self.active_date

    def wait_for_timeout(self, _milliseconds):
        return None


class FakeSlotLocator:
    def __init__(self, page, selector, index=None):
        self.page = page
        self.selector = selector
        self.index = index

    @property
    def first(self):
        return self.nth(0)

    def count(self):
        if self.selector == ".slot-date":
            return len(self.page.schedules)
        if self.selector == ".slot-date.active":
            return int(self.page.active_date in self.page.schedules)
        if self.selector == ".timing:visible":
            return len(self.page.current_times)
        return 0

    def nth(self, index):
        return FakeSlotLocator(self.page, self.selector, index)

    def get_attribute(self, name):
        if self.selector in {".slot-date", ".slot-date.active"}:
            date = (
                self.page.active_date
                if self.selector == ".slot-date.active"
                else list(self.page.schedules)[self.index]
            )
            active = " active" if date == self.page.active_date else ""
            return f"slot-date{active} {date}"
        return ""

    def scroll_into_view_if_needed(self, timeout=0):
        return None

    def click(self, timeout=0):
        if self.selector == ".slot-date":
            self.page.active_date = list(self.page.schedules)[self.index]
        elif self.selector == ".timing:visible":
            self.page.selected.append(self.page.current_times[self.index])

    def inner_text(self, timeout=0):
        if self.selector == ".timing:visible":
            return self.page.current_times[self.index]
        return ""


def test_oladoc_driver_selects_time_only_after_exact_date_activation():
    page = FakeSlotPage({
        "2026-12-12": ["09:00 PM"],
        "2026-12-13": ["05:00 PM"],
    })
    driver = OladocDriver()
    driver.page = page

    assert driver.select_slot("2026-12-13", "17:00")
    assert page.active_date == "2026-12-13"
    assert page.selected == ["05:00 PM"]
    assert driver.selected_slot_is_available("2026-12-13", "17:00")


def test_oladoc_driver_refuses_a_time_missing_from_the_selected_date():
    page = FakeSlotPage({
        "2026-12-12": ["09:00 PM"],
        "2026-12-13": ["05:00 PM"],
    })
    driver = OladocDriver()
    driver.page = page

    assert not driver.select_slot("2026-12-13", "18:00")
    assert page.active_date == "2026-12-13"
    assert page.selected == []


def test_oladoc_driver_suggests_next_live_time_without_selecting_it():
    page = FakeSlotPage({
        "2026-12-12": ["09:00 PM"],
        "2026-12-13": ["04:30 PM", "05:00 PM"],
    })
    driver = OladocDriver()
    driver.page = page
    driver._doctor = {"provider_doctor_id": "3637096"}

    alternative = driver.next_available_slot("2026-12-12", "21:00")

    assert alternative == {
        "date": "2026-12-13",
        "timeLabel": "04:30 PM",
        "time24": "16:30",
        "clinicId": "3394",
        "slotId": "3637096:3394:2026-12-13:16:30",
    }
    assert page.selected == []
