"""apk-v69 tests: a category must be a final (leaf) category, and a
saved offer is a snapshot of the category it was created with.

Live failure, Dec 7 2026 (v1.66): his Quest 3S draft saved category
184645 ("Standalone VR Headsets"), a parent, and eBay refused the
publish with error 25005 ("The category selected is not a leaf
category"). Two defects, both fixed here:
(1) Suggest offered parents: get_category_suggestions returns leaf
suggestions plus each suggestion's ancestor nodes
(categoryTreeNodeAncestors), and the old recursive walk over the whole
response collected every ancestor id as a pick — three Suggest picks
in a row were all parents.
(2) The stale offer: _do_publish reuses a saved offer_id and never
updates it, and the snapshot rules covered policy (v34), condition
(v35), and quantity (v63) but NOT category — so every retry
re-published the stale 184645 offer even after he picked a new
category, and 25005 was not in the publish-failure discard set.

eBay is always mocked; no test here reaches the network. Storage dirs
are monkeypatched to a temp dir per test. Category IDs here are
eBay's real taxonomy IDs (184645) and dummy leaf IDs; no real policy
ID, address, or secret appears in code, fixtures, or test output.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PY_DIR = os.path.join(REPO, "app", "src", "main", "python")
sys.path.insert(0, PY_DIR)

import app as m  # noqa: E402  (imports cleanly; __main__ guard prevents serving)


def tearDownModule():
    sys.modules.pop("app", None)


def _fake_resp(payload, status=200):
    r = mock.Mock()
    r.status_code = status
    r.json.return_value = payload
    return r


# The get_category_suggestions response shape, exactly as eBay's docs
# describe it (Taxonomy API Quick Start Guide): each suggestion is a
# leaf category, and it carries its ancestor nodes with their own ids.
SUGGEST_PAYLOAD = {"categorySuggestions": [
    {"category": {"categoryId": "31387", "categoryName": "Wristwatches"},
     "categoryTreeNodeLevel": 4,
     "categoryTreeNodeAncestors": [
         {"categoryId": "260325", "categoryName": "Watches",
          "categoryTreeNodeLevel": 3},
         {"categoryId": "14339", "categoryName": "Watches, Parts & Accessories",
          "categoryTreeNodeLevel": 2},
         {"categoryId": "1", "categoryName": "Collectibles",
          "categoryTreeNodeLevel": 1}]},
    {"category": {"categoryId": "178893", "categoryName": "Figurines"},
     "categoryTreeNodeLevel": 3,
     "categoryTreeNodeAncestors": [
         {"categoryId": "178830", "categoryName": "Decorative Collectibles",
          "categoryTreeNodeLevel": 2},
         {"categoryId": "1", "categoryName": "Collectibles",
          "categoryTreeNodeLevel": 1}]},
]}

# His live case in the same shape: the leaf sits under 184645
# ("Standalone VR Headsets"), the parent that was saved and refused.
QUEST_PAYLOAD = {"categorySuggestions": [
    {"category": {"categoryId": "180985", "categoryName": "Meta Quest 3S"},
     "categoryTreeNodeLevel": 4,
     "categoryTreeNodeAncestors": [
         {"categoryId": "184645", "categoryName": "Standalone VR Headsets",
          "categoryTreeNodeLevel": 3}]},
]}


class CategoryIsLeafTest(unittest.TestCase):
    def setUp(self):
        m._leaf_cache.clear()

    def _leaf(self, payload, status=200):
        with mock.patch.object(m, "_app_token", return_value="tok"), \
             mock.patch.object(m.requests, "get",
                               return_value=_fake_resp(payload, status)) as get:
            return m._category_is_leaf("123"), get

    def test_leaf_has_no_child_nodes(self):
        leaf, get = self._leaf(
            {"category": {"categoryId": "123", "categoryName": "Plates"}})
        self.assertTrue(leaf)
        args, kwargs = get.call_args
        self.assertIn("get_category_subtree", args[0])
        self.assertEqual(kwargs.get("params"), {"category_id": "123"})
        self.assertEqual(kwargs.get("headers"),
                         {"Authorization": "Bearer tok"})
        self.assertEqual(kwargs.get("timeout"), 30)

    def test_parent_with_children_is_not_a_leaf(self):
        leaf, _get = self._leaf(
            {"category": {"categoryId": "184645",
                          "categoryName": "Standalone VR Headsets"},
             "childCategoryTreeNodes": [
                 {"category": {"categoryId": "180985",
                               "categoryName": "Meta Quest 3S"}}]})
        self.assertFalse(leaf)

    def test_empty_children_is_a_leaf(self):
        leaf, _get = self._leaf(
            {"category": {"categoryId": "123", "categoryName": "Plates"},
             "childCategoryTreeNodes": []})
        self.assertTrue(leaf)

    def test_wrapped_category_tree_node_shape(self):
        leaf, _get = self._leaf(
            {"categoryTreeNode": {
                "category": {"categoryId": "123", "categoryName": "Plates"}}})
        self.assertTrue(leaf)

    def test_404_is_not_a_leaf(self):
        leaf, _get = self._leaf({}, status=404)
        self.assertFalse(leaf)

    def test_400_is_not_a_leaf(self):
        leaf, _get = self._leaf({}, status=400)
        self.assertFalse(leaf)

    def test_500_is_unknown_not_a_block(self):
        leaf, _get = self._leaf({}, status=500)
        self.assertIsNone(leaf)

    def test_network_failure_is_unknown(self):
        with mock.patch.object(m, "_app_token", return_value="tok"), \
             mock.patch.object(m.requests, "get",
                               side_effect=m.requests.RequestException("boom")):
            self.assertIsNone(m._category_is_leaf("123"))

    def test_empty_id_never_calls_ebay(self):
        with mock.patch.object(m.requests, "get") as get:
            self.assertIsNone(m._category_is_leaf("   "))
        self.assertEqual(get.call_count, 0)

    def test_result_is_cached_for_a_day(self):
        payload = {"category": {"categoryId": "123",
                                "categoryName": "Plates"}}
        with mock.patch.object(m, "_app_token", return_value="tok"), \
             mock.patch.object(m.requests, "get",
                               return_value=_fake_resp(payload)) as get:
            self.assertTrue(m._category_is_leaf("123"))
            self.assertTrue(m._category_is_leaf("123"))
        self.assertEqual(get.call_count, 1)

    def test_unknown_is_not_cached(self):
        with mock.patch.object(m, "_app_token", return_value="tok"), \
             mock.patch.object(m.requests, "get",
                               return_value=_fake_resp({}, status=500)) as get:
            self.assertIsNone(m._category_is_leaf("123"))
            self.assertIsNone(m._category_is_leaf("123"))
        self.assertEqual(get.call_count, 2)


class SuggestionLeafCategoriesTest(unittest.TestCase):
    def test_only_suggestion_nodes_are_returned(self):
        got = m._suggestion_leaf_categories(SUGGEST_PAYLOAD)
        self.assertEqual(got, [("31387", "Wristwatches"),
                               ("178893", "Figurines")])

    def test_ancestors_are_never_picks(self):
        got = m._suggestion_leaf_categories(SUGGEST_PAYLOAD)
        ids = [cid for cid, _name in got]
        for ancestor in ("260325", "14339", "178830", "1"):
            self.assertNotIn(ancestor, ids)

    def test_the_quest_parent_is_excluded(self):
        got = m._suggestion_leaf_categories(QUEST_PAYLOAD)
        self.assertEqual(got, [("180985", "Meta Quest 3S")])
        self.assertNotIn("184645", [cid for cid, _name in got])

    def test_duplicates_are_removed(self):
        payload = {"categorySuggestions": [
            {"category": {"categoryId": "5", "categoryName": "A"}},
            {"category": {"categoryId": "5", "categoryName": "A"}}]}
        self.assertEqual(m._suggestion_leaf_categories(payload), [("5", "A")])

    def test_unexpected_shapes_return_nothing(self):
        self.assertEqual(m._suggestion_leaf_categories({}), [])
        self.assertEqual(m._suggestion_leaf_categories(None), [])
        self.assertEqual(
            m._suggestion_leaf_categories({"categorySuggestions": "junk"}),
            [])


class CategorySuggestLeafTest(unittest.TestCase):
    def _suggest(self, payload, leaf_map=None):
        import contextlib
        client = m.app.test_client()
        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch.object(m, "_app_token", return_value="tok"))
        stack.enter_context(
            mock.patch.object(m.requests, "get",
                              return_value=_fake_resp(payload)))
        if leaf_map is not None:
            stack.enter_context(mock.patch.object(
                m, "_category_is_leaf",
                side_effect=lambda cid: leaf_map.get(cid)))
        with stack:
            return client.post("/api/ebay/category-suggest",
                               json={"q": "Meta Quest 3S"})

    def test_suggest_offers_leaves_only(self):
        """The live failure: three Suggest picks in a row were parents."""
        resp = self._suggest(SUGGEST_PAYLOAD)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["suggestions"], [
            {"id": "31387", "name": "Wristwatches"},
            {"id": "178893", "name": "Figurines"},
        ])

    def test_suggest_excludes_the_quest_parent(self):
        resp = self._suggest(QUEST_PAYLOAD)
        self.assertEqual(resp.get_json()["suggestions"], [
            {"id": "180985", "name": "Meta Quest 3S"},
        ])

    def test_fallback_verifies_walked_ids_as_leaves(self):
        """An unexpected shape still offers leaves, never parents."""
        payload = {"weird": {"categoryId": "111", "categoryName": "Leaf",
                             "nested": {"categoryId": "222",
                                        "categoryName": "Parent"}}}
        resp = self._suggest(payload,
                             leaf_map={"111": True, "222": False})
        self.assertEqual(resp.get_json()["suggestions"], [
            {"id": "111", "name": "Leaf"},
        ])

    def test_suggest_still_caps_at_12(self):
        payload = {"categorySuggestions": [
            {"category": {"categoryId": str(i), "categoryName": "Cat %d" % i}}
            for i in range(20)]}
        resp = self._suggest(payload)
        self.assertEqual(len(resp.get_json()["suggestions"]), 12)


class CategoryLeafEndpointTest(unittest.TestCase):
    def test_leaf_answer(self):
        client = m.app.test_client()
        with mock.patch.object(m, "_category_is_leaf", return_value=True):
            resp = client.get("/api/ebay/category-leaf?category_id=178893")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(),
                         {"category_id": "178893", "is_leaf": True})

    def test_parent_answer(self):
        client = m.app.test_client()
        with mock.patch.object(m, "_category_is_leaf", return_value=False):
            resp = client.get("/api/ebay/category-leaf?category_id=184645")
        self.assertEqual(resp.get_json(),
                         {"category_id": "184645", "is_leaf": False})

    def test_unknown_answer_is_null(self):
        client = m.app.test_client()
        with mock.patch.object(m, "_category_is_leaf", return_value=None):
            resp = client.get("/api/ebay/category-leaf?category_id=123")
        self.assertEqual(resp.get_json()["is_leaf"], None)

    def test_missing_category_is_rejected(self):
        client = m.app.test_client()
        resp = client.get("/api/ebay/category-leaf")
        self.assertEqual(resp.status_code, 400)


class LeafReadinessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = {}
        for attr, sub in (("DRAFTS_DIR", "drafts"), ("PHOTOS_DIR", "photos")):
            self.orig[attr] = getattr(m, attr)
            p = os.path.join(self.tmp, sub)
            os.makedirs(p, exist_ok=True)
            setattr(m, attr, p)
        self.draft = {"id": "d1", "photos": ["p.jpg"]}
        self.fields = {
            "title": "Test item", "description": "A test item.",
            "price_val": 10.0, "condition": "NEW", "condition_details": "",
            "category_id": "184645", "fulfillment_id": "111",
            "payment_id": "222", "return_id": "333",
            "attributes": {}, "best_offer_terms": None,
        }

    def tearDown(self):
        for attr, val in self.orig.items():
            setattr(m, attr, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _readiness(self, leaf, category_id="184645"):
        f = dict(self.fields)
        f["category_id"] = category_id
        with mock.patch.object(m, "_check_fulfillment_policy",
                               return_value=None), \
             mock.patch.object(m, "_category_conditions",
                               return_value=(["NEW"], False)), \
             mock.patch.object(m, "_category_aspects",
                               return_value=(None, None)), \
             mock.patch.object(m, "_category_is_leaf",
                               return_value=leaf):
            return m._listing_readiness(dict(self.draft), f, "tok")

    def test_non_leaf_blocks_with_plain_suggest_message(self):
        problems, _notes = self._readiness(False)
        self.assertEqual(len(problems), 1)
        self.assertIn("not a final one", problems[0])
        self.assertIn("Tap Suggest", problems[0])

    def test_leaf_passes(self):
        problems, _notes = self._readiness(True, category_id="180985")
        self.assertEqual(problems, [])

    def test_unknown_check_is_a_note_not_a_block(self):
        problems, notes = self._readiness(None)
        self.assertEqual(problems, [])
        self.assertTrue(any("final one" in n for n in notes))

    def test_missing_category_still_reports_the_old_message(self):
        problems, _notes = self._readiness(True, category_id="")
        self.assertEqual(problems, ["Pick an eBay category first (tap Suggest)."])


class LeafPromptTest(unittest.TestCase):
    def test_prompt_requires_a_final_category(self):
        self.assertIn("It must be a final category", m.IDENTIFY_PROMPT)
        self.assertIn("no smaller categories under it", m.IDENTIFY_PROMPT)
        self.assertIn("leave the category blank", m.IDENTIFY_PROMPT)


class PlainError25005Test(unittest.TestCase):
    def test_25005_still_directs_to_suggest(self):
        """Scope item 7: if eBay ever still returns 25005, the plain
        message directing him to Suggest must still show."""
        resp = _fake_resp({"errors": [{"errorId": "25005",
            "message": "The eBay listing associated with the inventory "
            "item, or the unpublished offer has an invalid category ID. "
            "The category selected is not a leaf category."}]}, status=400)
        msg = m._plain_ebay_error(resp)
        self.assertTrue(msg.startswith(
            "eBay did not accept that category. Tap Suggest"))
        self.assertIn("(error 25005)", msg)


FLAT_FOR = lambda pid: {"fulfillmentPolicyId": pid, "name": "Dummy Flat",
                        "marketplaceId": "EBAY_US",
                        "shippingOptions": [{"optionType": "DOMESTIC",
                                             "costType": "FLAT_RATE",
                                             "shippingServices": [{"shippingServiceCode": "USPSParcel"}]}]}

LEAF_ID = "180985"
PARENT_ID = "184645"


class _PublishChainBase(unittest.TestCase):
    """_do_publish with eBay fully mocked + a call log (v34 pattern)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.orig = {}
        for attr, sub in (("DRAFTS_DIR", "drafts"), ("PHOTOS_DIR", "photos")):
            self.orig[attr] = getattr(m, attr)
            p = os.path.join(self.tmp, sub)
            os.makedirs(p, exist_ok=True)
            setattr(m, attr, p)
        self.photo = os.path.join(m.PHOTOS_DIR, "p.jpg")
        with open(self.photo, "wb") as f:
            f.write(b"\xff\xd8fakejpgbytes")
        self.calls = []
        self.publish_error = None
        self.offer_error = None
        self.offer_payload = None
        self.get_offer = None
        self.leaf = True

    def tearDown(self):
        for attr, val in self.orig.items():
            setattr(m, attr, val)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_call(self, method, path, token, payload=None):
        self.calls.append((method, path))
        if (method, path) == ("GET", "/sell/inventory/v1/location"):
            return {"locations": [{"merchantLocationKey": "LOC1"}]}
        if method == "GET" and path.startswith(
                "/sell/account/v1/fulfillment_policy/"):
            return FLAT_FOR(path.rsplit("/", 1)[-1])
        if method == "PUT" and path.startswith(
                "/sell/inventory/v1/inventory_item/"):
            return {}
        if (method, path) == ("POST", "/sell/inventory/v1/offer"):
            if self.offer_error is not None:
                raise self.offer_error
            self.offer_payload = payload
            return {"offerId": "OFFER-NEW"}
        if method == "GET" and path.startswith("/sell/inventory/v1/offer?"):
            if self.get_offer is None:
                raise AssertionError("unexpected GET offer call")
            return self.get_offer
        if method == "POST" and path.startswith("/sell/inventory/v1/offer/"):
            if self.publish_error is not None:
                raise self.publish_error
            return {"listingId": "999"}
        if method == "DELETE" and path.startswith("/sell/inventory/v1/offer/"):
            return {}
        if method == "GET" and path.startswith("/sell/listing/v1/item/"):
            return {}
        raise AssertionError(f"unexpected eBay call {method} {path}")

    def _fields(self, category_id=LEAF_ID):
        return {"title": "Test item", "description": "A test item.",
                "price_val": 10.0, "condition": "NEW",
                "condition_details": "", "category_id": category_id,
                "fulfillment_id": "111", "payment_id": "222",
                "return_id": "333", "attributes": {},
                "best_offer_terms": None}

    def _run(self, draft, fields):
        with mock.patch.object(m, "_ebay_access_token",
                               return_value="tok"), \
                mock.patch.object(m, "_ebay_upload_picture",
                                  return_value="https://i.ebayimg.com/fake.jpg"), \
                mock.patch.object(m, "_category_aspects",
                                  return_value=(None, None)), \
                mock.patch.object(m, "_category_conditions",
                                  return_value=(["NEW"], False)), \
                mock.patch.object(m, "_category_is_leaf",
                                  return_value=self.leaf), \
                mock.patch.object(m, "_ebay_call",
                                  side_effect=self._fake_call), \
                mock.patch.object(m, "EBAY_MERCHANT_LOCATION_KEY", ""):
            return m._do_publish(draft, fields)

    def _deletes(self):
        return [p for (method, p) in self.calls if method == "DELETE"]

    def _offer_posts(self):
        return [p for (method, p) in self.calls
                if (method, p) == ("POST", "/sell/inventory/v1/offer")]

    def _saved(self, draft_id):
        return m._load_draft(draft_id)


class CategorySnapshotChainTest(_PublishChainBase):
    def test_recorded_category_mismatch_discards(self):
        """A category change discards the saved offer (v34/v35/v63)."""
        d = {"id": "d1", "photos": ["p.jpg"], "ebay_offer_id": "OLD-OFFER",
             "ebay_offer_category": PARENT_ID}
        listing_id, _url = self._run(d, self._fields())
        self.assertEqual(listing_id, "999")
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OLD-OFFER"])
        self.assertEqual(len(self._offer_posts()), 1)
        self.assertEqual(self.offer_payload["categoryId"], LEAF_ID)
        saved = self._saved("d1")
        self.assertEqual(saved["ebay_offer_id"], "OFFER-NEW")
        self.assertEqual(saved["ebay_offer_category"], LEAF_ID)

    def test_recorded_category_match_reuses(self):
        d = {"id": "d1", "photos": ["p.jpg"], "ebay_offer_id": "OLD-OFFER",
             "ebay_offer_category": LEAF_ID}
        listing_id, _url = self._run(d, self._fields())
        self.assertEqual(listing_id, "999")
        self.assertEqual(self._deletes(), [])
        self.assertEqual(self._offer_posts(), [])

    def test_no_recorded_category_preserves_reuse(self):
        """Pre-v69 drafts carry no recorded category: reuse is kept."""
        d = {"id": "d1", "photos": ["p.jpg"], "ebay_offer_id": "OLD-OFFER"}
        listing_id, _url = self._run(d, self._fields())
        self.assertEqual(listing_id, "999")
        self.assertEqual(self._deletes(), [])
        self.assertEqual(self._offer_posts(), [])

    def test_fresh_offer_records_its_category(self):
        d = {"id": "d1", "photos": ["p.jpg"]}
        listing_id, _url = self._run(d, self._fields())
        self.assertEqual(listing_id, "999")
        saved = self._saved("d1")
        self.assertEqual(saved["ebay_offer_category"], LEAF_ID)

    def test_25002_reuse_records_offer_category(self):
        """The 25002 branch reads categoryId off eBay's GET offer."""
        self.offer_error = m._EbayApiError(
            "An offer already exists for this SKU (error 25002)",
            status=400, error_id="25002")
        self.get_offer = {"offers": [{
            "offerId": "OFFER-EXISTING",
            "categoryId": LEAF_ID,
            "availableQuantity": 1,
            "listingPolicies": {"fulfillmentPolicyId": "111"}}]}
        d = {"id": "d1", "photos": ["p.jpg"]}
        listing_id, _url = self._run(d, self._fields())
        self.assertEqual(listing_id, "999")
        saved = self._saved("d1")
        self.assertEqual(saved["ebay_offer_id"], "OFFER-EXISTING")
        self.assertEqual(saved["ebay_offer_category"], LEAF_ID)

    def test_25002_reuse_without_category_leaves_record_untouched(self):
        self.offer_error = m._EbayApiError(
            "An offer already exists for this SKU (error 25002)",
            status=400, error_id="25002")
        self.get_offer = {"offers": [{
            "offerId": "OFFER-EXISTING",
            "availableQuantity": 1,
            "listingPolicies": {"fulfillmentPolicyId": "111"}}]}
        d = {"id": "d1", "photos": ["p.jpg"]}
        listing_id, _url = self._run(d, self._fields())
        self.assertEqual(listing_id, "999")
        saved = self._saved("d1")
        self.assertNotIn("ebay_offer_category", saved)

    def test_25005_failure_discards_the_stale_offer(self):
        """The required sequence: publish fails 25005 on a non-leaf
        category (the leaf check could not run, so readiness passed
        with a note), the stale offer is discarded, he picks a leaf,
        List again goes through with a fresh offer carrying it."""
        self.leaf = None
        self.publish_error = m._EbayApiError(
            "The category selected is not a leaf category (error 25005)",
            status=400, error_id="25005")
        d = {"id": "d1", "photos": ["p.jpg"]}
        with self.assertRaises(RuntimeError):
            self._run(d, self._fields(category_id=PARENT_ID))
        saved = self._saved("d1")
        self.assertNotIn("ebay_offer_id", saved)
        self.assertNotIn("ebay_offer_category", saved)
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OFFER-NEW"])
        # He picks a leaf; List again creates fresh and goes through.
        self.leaf = True
        self.publish_error = None
        self.calls = []
        listing_id, _url = self._run(
            dict(saved), self._fields(category_id=LEAF_ID))
        self.assertEqual(listing_id, "999")
        self.assertEqual(len(self._offer_posts()), 1)
        self.assertEqual(self.offer_payload["categoryId"], LEAF_ID)
        saved = self._saved("d1")
        self.assertEqual(saved["ebay_offer_category"], LEAF_ID)

    def test_existing_draft_unblocked_without_starting_over(self):
        """His Quest 3S draft: stored 184645 + a saved offer from the
        failed publish, no recorded category. He picks a leaf; the
        first List still hits the stale offer and fails 25005, but
        that failure now discards it, so the next List succeeds with
        a fresh offer carrying the leaf. No new draft needed."""
        d = {"id": "d1", "photos": ["p.jpg"], "ebay_offer_id": "OLD-OFFER"}
        self.publish_error = m._EbayApiError(
            "The category selected is not a leaf category (error 25005)",
            status=400, error_id="25005")
        with self.assertRaises(RuntimeError):
            self._run(d, self._fields())
        saved = self._saved("d1")
        self.assertNotIn("ebay_offer_id", saved)
        self.assertEqual(self._deletes(),
                         ["/sell/inventory/v1/offer/OLD-OFFER"])
        # List again: fresh offer, leaf category, live.
        self.publish_error = None
        self.calls = []
        listing_id, _url = self._run(
            dict(saved), self._fields())
        self.assertEqual(listing_id, "999")
        self.assertEqual(len(self._offer_posts()), 1)
        self.assertEqual(self.offer_payload["categoryId"], LEAF_ID)

    def test_other_publish_failure_keeps_the_offer(self):
        """F3 reuse is intact for failures that are not a stale offer."""
        self.publish_error = RuntimeError("eBay is having a bad day")
        d = {"id": "d1", "photos": ["p.jpg"], "ebay_offer_id": "OLD-OFFER",
             "ebay_offer_category": LEAF_ID}
        m._save_draft(d)  # the draft exists on disk; publish never saves it
        with self.assertRaises(RuntimeError):
            self._run(d, self._fields())
        saved = self._saved("d1")
        self.assertEqual(saved["ebay_offer_id"], "OLD-OFFER")
        self.assertEqual(self._deletes(), [])


if __name__ == "__main__":
    unittest.main()
