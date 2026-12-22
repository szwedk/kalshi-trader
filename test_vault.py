"""Generated keys, mock Security.framework and blocked network. No Mac or account required."""

import ctypes as c
import socket
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.append(str(Path(__file__).resolve().parent))
import kalshi_api
import vault


KEY_ID = "offline-vault-key"


def put(pointer, value):
    pointer._obj.value = value
    return 0


class VaultTests(unittest.TestCase):
    def mock(self, obj, attr, **kwargs):
        p = patch.object(obj, attr, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        self.mock(socket.socket, "connect", side_effect=AssertionError("No network"))
        self.mock(socket, "create_connection", side_effect=AssertionError("No network"))
        self.api = self.mock(kalshi_api.Client, "_request", autospec=True)
        self.api.return_value = {"api_keys": [{
            "api_key_id": KEY_ID, "key_type": "ed25519", "scopes": ["read", "write::trade"]
        }]}
        self.client = kalshi_api.Client(KEY_ID, kalshi_api.Ed25519PrivateKey.generate())
        self.client.get("/api_keys")
        self.api.reset_mock()
        self.sec, self.core = Mock(), Mock()
        self.libs = self.mock(c, "CDLL", side_effect=lambda path:
                              self.sec if path.endswith("/Security") else self.core)
        self.mock(sys, "platform", new="darwin")
        self.mock(vault.pwd, "getpwuid", return_value=Mock(pw_dir="/Users/offline"))
        self.sec.SecKeychainGetUserInteractionAllowed.side_effect = lambda p: put(p, 1)
        self.sec.SecKeychainSetUserInteractionAllowed.return_value = 0
        self.sec.SecKeychainOpen.side_effect = lambda path, p: put(p, 12)
        self.sec.SecKeychainGetStatus.side_effect = lambda chain, p: put(p, 7)
        self.sec.SecKeychainAddGenericPassword.side_effect = self.write
        self.sec.SecKeychainFindGenericPassword.side_effect = self.find
        self.sec.SecKeychainItemFreeContent.return_value = 0
        self.sec.SecKeychainItemDelete.side_effect = self.remove
        self.stored = None

    def write(self, chain, slen, service, alen, account, length, data, out):
        self.assertEqual(chain.value, 12)
        self.assertEqual((slen, service, alen, account), vault._ITEM)
        self.assertNotIn(KEY_ID.encode(), service + account)
        if self.stored is not None:
            return vault._DUPLICATE
        self.stored = c.string_at(data, length)
        return 0

    def find(self, chain, slen, service, alen, account, length, data, item):
        self.assertEqual(chain.value, 12)
        self.assertEqual((slen, service, alen, account), vault._ITEM)
        if self.stored is None:
            return vault._MISSING
        if item is not None:
            self.assertIsNone(length)
            self.assertIsNone(data)
            return put(item, 23)
        self.native = c.create_string_buffer(self.stored)
        put(length, len(self.stored))
        return put(data, c.addressof(self.native))

    def remove(self, item):
        self.assertEqual(item.value, 23)
        self.stored = None
        return 0

    def test_round_trip_and_delete(self):
        vault.save(self.client)
        self.assertEqual(len(self.stored), len(KEY_ID) + 32)
        buf = self.sec.SecKeychainAddGenericPassword.call_args.args[-2]
        self.assertFalse(any(buf))
        self.api.assert_not_called()
        loaded = vault.load()
        self.assertTrue(loaded._verified)
        self.api.assert_called_once_with(loaded, "GET", "/api_keys", query={})
        self.client._key.public_key().verify(loaded._key.sign(b"check"), b"check")
        vault.forget()
        vault.forget()
        self.assertIsNone(self.stored)
        self.sec.SecKeychainItemFreeContent.assert_called_once()
        self.sec.SecKeychainItemDelete.assert_called_once()
        self.assertEqual(self.core.CFRelease.call_count, 5)
        self.assertEqual(self.sec.SecKeychainSetUserInteractionAllowed.call_args_list,
                         [call(0), call(1)] * 4)
        self.assertEqual(self.sec.SecKeychainOpen.call_args.args[0],
                         b"/Users/offline/Library/Keychains/login.keychain-db")

    def test_repeated_enable_cannot_switch_keys(self):
        vault.save(self.client)
        before = self.stored
        vault.save(self.client)
        self.client._key = kalshi_api.Ed25519PrivateKey.generate()
        with self.assertRaises(kalshi_api.InvalidResponse):
            vault.save(self.client)
        self.assertEqual(self.stored, before)
        self.sec.SecKeychainItemDelete.assert_not_called()

    def test_no_unverified_save_or_non_mac_access(self):
        with patch.object(sys, "platform", "linux"):
            for action in (vault.load, vault.forget, lambda: vault.save(self.client)):
                with self.assertRaises(kalshi_api.InvalidResponse):
                    action()
        self.client._verified = False
        with self.assertRaises(kalshi_api.InvalidResponse):
            vault.save(self.client)
        self.libs.assert_not_called()

    def test_unavailable_library_and_locked_keychain(self):
        self.libs.side_effect = OSError(KEY_ID)
        with self.assertRaises(kalshi_api.InvalidResponse) as error:
            vault.load()
        self.assertNotIn(KEY_ID, str(error.exception))
        self.libs.side_effect = [self.sec, self.core]
        self.sec.SecKeychainGetStatus.side_effect = lambda chain, p: put(p, 6)
        with self.assertRaises(kalshi_api.InvalidResponse):
            vault.load()
        self.sec.SecKeychainFindGenericPassword.assert_not_called()
        self.assertEqual(self.sec.SecKeychainSetUserInteractionAllowed.call_args_list,
                         [call(0), call(1)])
        self.core.CFRelease.assert_called_once()
        self.api.assert_not_called()

    def test_cannot_disable_prompts(self):
        self.sec.SecKeychainSetUserInteractionAllowed.return_value = -50
        with self.assertRaises(kalshi_api.InvalidResponse):
            vault.load()
        self.sec.SecKeychainOpen.assert_not_called()
        self.api.assert_not_called()

    def test_missing_corrupt_and_denied_item(self):
        for data in (None, b"", b"short", b"x" * 161, b"\xff" * 40, b"?" * 40):
            self.stored = data
            with self.assertRaises(kalshi_api.InvalidResponse):
                vault.load()
        self.assertEqual(self.sec.SecKeychainItemFreeContent.call_count, 5)
        self.sec.SecKeychainFindGenericPassword.side_effect = None
        self.sec.SecKeychainFindGenericPassword.return_value = -25308
        for action in (vault.forget, vault.load):
            with self.assertRaises(kalshi_api.InvalidResponse):
                action()
        self.api.assert_not_called()

    def test_revoked_permissions_and_failed_deletion(self):
        vault.save(self.client)
        self.api.return_value["api_keys"][0]["scopes"].append("write::transfer")
        with self.assertRaises(kalshi_api.InvalidResponse):
            vault.load()
        self.api.assert_called_once()
        self.sec.SecKeychainItemDelete.side_effect = None
        self.sec.SecKeychainItemDelete.return_value = -25308
        with self.assertRaises(kalshi_api.InvalidResponse):
            vault.forget()
        self.assertIsNotNone(self.stored)
        self.assertEqual([x.args[0].value for x in self.core.CFRelease.call_args_list],
                         [12, 12, 23, 12])


if __name__ == "__main__":
    unittest.main()
