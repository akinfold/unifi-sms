from decimal import Decimal
import unittest

from inbox.balance_profiles import (
    _CATALOG, carrier_details, manual_profile, network_hint, parse_balance, recognize_amount,
    test_profile as build_test_profile, validate_recognition,
)


class BalanceParsingTests(unittest.TestCase):
    def test_decimal_formats(self):
        for value, expected in (
            ("0", "0"), ("12.50", "12.50"), ("12,50", "12.50"),
            ("1,234.56", "1234.56"), ("1.234,56", "1234.56"),
            ("1 234,56", "1234.56"), ("1\u202f234,56", "1234.56"),
            ("-12.50", "-12.50"), ("−12,50", "-12.50"),
        ):
            with self.subTest(value=value):
                self.assertEqual(parse_balance(f"Balance: {value} EUR", {"currency": "EUR"}), Decimal(expected))

    def test_currency_prefix_and_data_coexist(self):
        self.assertEqual(parse_balance("Your balance is £12.50, data 2 GB", {"currency": "GBP"}), Decimal("12.50"))
        self.assertEqual(parse_balance("Guthaben: 12,50 €", {"currency": "EUR"}), Decimal("12.50"))

    def test_ruble_balance_formats(self):
        profile = {"currency": "RUB"}
        for text, expected in (
            ("Баланс: 23,50 руб.", "23.50"),
            ("Баланс −12,50 р.", "-12.50"),
            ("Остаток 1 234,56 рублей", "1234.56"),
            ("Баланс 0 ₽", "0"),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_balance(text, profile), Decimal(expected))
        self.assertIsNone(parse_balance("Баланс 10 руб. Бонус 20 руб.", profile))

    def test_damaged_megafon_reply_requires_the_matching_profile_and_full_reply(self):
        profile = carrier_details("25002")[1][0]
        reply = "????Ñ? ??????????Ñ?: -12,34 Ñ?Ñ???."
        self.assertEqual(parse_balance(reply, profile), Decimal("-12.34"))
        for overrides in (
            {"id": "manual"}, {"id": "mts-ru:prepaid"}, {"code": "*123#"},
            {"transport": "sms"}, {"currency": "EUR"}, {"marker": "Balance:"},
        ):
            with self.subTest(overrides=overrides):
                self.assertIsNone(parse_balance(reply, profile | overrides))
        for other_reply in (
            reply + " 56 RUB", reply.replace("-12,34", "12.05.2026"),
            reply.replace("-12,34", "1234567890123"), reply.replace("Ñ?Ñ???.", "??????."),
        ):
            with self.subTest(reply=other_reply):
                self.assertIsNone(parse_balance(other_reply, profile))

    def test_fail_closed_on_ambiguous_or_unrelated_numbers(self):
        for value in (
            "Balance: 1,234 EUR", "Balance: 1.234 EUR", "Balance: 12.05.2026 EUR",
            "Balance: 12/05/2026 EUR", "Balance 2 GB", "Balance: 12.50 USD",
            "Balance EUR 10; bonus EUR 20", "Balance EUR 10; renewal EUR 10",
            "Renewal price EUR 10", "Balance 2 GB; top up EUR 10", "Balance expires 2026; EUR 10",
            "Balance: EUR 1 23", "Balance: EUR 12.1234", "Balance: 10 EUR MB",
            "Balance bonus: EUR 10", "Balance EUR 10; bonus USD 20", "Balance: 9999999999999 EUR", "Balance: \x0010 EUR",
            "Balance: EUR 10\n" + "x" * 4096,
        ):
            with self.subTest(value=value):
                self.assertIsNone(parse_balance(value, {"currency": "EUR"}))

    def test_literal_marker_pins_amount_and_agreed_currency(self):
        profile = {"currency": "USD", "marker": "Main credit: "}
        self.assertEqual(parse_balance("Data 3GB; Main credit: 10.25; bonus $5", profile), Decimal("10.25"))
        self.assertEqual(parse_balance("Main credit: $0", profile), Decimal("0"))
        for text in ("Main credit: 2 GB", "Main credit: 12/05/2026", "Main credit: 10 EUR", "Main credit: 10e5", "Main credit: 10GB", "Main credit: 10; Main credit: 20"):
            self.assertIsNone(parse_balance(text, profile))
        self.assertIsNone(parse_balance("Main credit: 10", {"currency": "", "marker": "Main credit: "}))
        self.assertEqual(parse_balance("Balance: 350 XOF", {"currency": "XOF"}), Decimal("350"))

    def test_invalid_profile_does_not_parse(self):
        for profile in ({}, None, {"currency": "eur"}, {"currency": "EUR", "marker": ".*\n"}):
            self.assertIsNone(parse_balance("Balance: 10 EUR", profile))


class BalanceProfileTests(unittest.TestCase):
    def test_catalog_requests_pass_validation_and_prefer_ussd(self):
        for network in _CATALOG:
            with self.subTest(network=network):
                label, routes = carrier_details(network)
                self.assertTrue(label)
                self.assertTrue(network_hint(network))
                self.assertEqual(routes, sorted(routes, key=lambda route: route["transport"] == "sms"))
                for route in routes:
                    self.assertTrue(route["source"].startswith("https://"))
                    self.assertEqual(route["sender"], "")
        routes = carrier_details("26201")[1]
        self.assertEqual([route["transport"] for route in routes], ["ussd", "sms"])
        routes[0]["code"] = "changed"
        self.assertEqual(carrier_details("26201")[1][0]["code"], "*100#")
        ee, = carrier_details("23430")[1]
        self.assertEqual((ee["transport"], ee["destination"], ee["text"]), ("sms", "150", "BALANCE"))

    def test_russian_catalog_uses_exact_home_network_and_documented_code(self):
        for network, carrier, code in (
            ("25001", "MTS", "*100#"), ("25002", "MegaFon", "*100#"),
            ("25099", "Beeline", "*102#"), ("25020", "T2", "*105#"),
        ):
            with self.subTest(network=network):
                label, routes = carrier_details(network)
                self.assertIn(carrier, label)
                profile = routes[0]
                self.assertEqual((profile["transport"], profile["code"], profile["currency"]),
                                 ("ussd", code, "RUB"))
                self.assertEqual(carrier_details(network + "0"), ("", []))
        self.assertIn("AT&T", carrier_details("310410")[0])
        for unmatched in ("", "25088", "31041", "3104107"):
            self.assertEqual(carrier_details(unmatched), ("", []))

    def test_edited_request_uses_the_catalog_parser_only_for_an_exact_match(self):
        payload = {"transport": "ussd", "code": "*100#", "currency": "RUB"}
        self.assertEqual(build_test_profile(payload, "25002")["id"], "megafon-ru:balance")
        self.assertEqual(build_test_profile({**payload, "code": "*123#"}, "25002")["id"], "manual")
        self.assertEqual(build_test_profile(payload, "250020")["id"], "manual")

    def test_currency_can_be_inferred_when_unambiguous(self):
        profile = {"currency": "", "marker": ""}
        self.assertEqual(recognize_amount("Balance: 12.50 EUR", profile), (Decimal("12.50"), "EUR"))
        self.assertEqual(recognize_amount("Balance: $12.50", profile), (None, ""))

    def test_manual_route_and_recognition_validation(self):
        payload = {"transport": "sms", "destination": "333", "text": "Saldo", "sender": "333", "currency": "MXN"}
        profile = manual_profile(payload)
        self.assertEqual(profile["sender"], "333")
        self.assertEqual(profile["timeout"], 90)
        self.assertEqual(manual_profile({**payload, "text": ""})["text"], "")
        self.assertEqual(profile["id"], "manual")
        self.assertEqual(validate_recognition(profile), {"currency": "MXN", "marker": ""})
        self.assertEqual(manual_profile({**payload, "currency": ""})["currency"], "")
        for change in (
            {"sender": ".*"}, {"currency": "mxn"}, {"currency": "ZZ"},
            {"marker": "\n"}, {"marker": " "}, {"marker": "x" * 81}, {"timeout": True},
            {"timeout": "30"}, {"timeout": 4}, {"timeout": 301},
            {"destination": "333;whoami"}, {"code": "*100#"}, {"transport": "voice"},
            {"eligible": True}, {"label": "bad\nlabel"}, {"currency": None},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                manual_profile({**payload, **change})

    def test_code_replies_accept_an_optional_exact_sender(self):
        payload = {"transport": "code", "code": "*777#", "currency": "USD", "sender": "+15551234567"}
        self.assertEqual(manual_profile(payload)["sender"], "+15551234567")
        self.assertEqual(manual_profile({**payload, "sender": ""})["sender"], "")
        with self.assertRaises(ValueError):
            manual_profile({**payload, "code": "*777#;x"})
        self.assertEqual(manual_profile({"transport": "ussd", "code": "*100#"})["currency"], "")

    def test_network_hints_are_only_mcc_mnc(self):
        for value in ("26201", "310410"):
            self.assertEqual(network_hint(value), value)
        for value in (None, 26201, "262", "2620100", "2620x", "26201 "):
            self.assertEqual(network_hint(value), "")
