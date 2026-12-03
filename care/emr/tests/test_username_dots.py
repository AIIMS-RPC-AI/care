from django.test import SimpleTestCase
from django.urls import resolve, reverse

from care.emr.resources.user.spec import is_valid_username


class UsernameWithDotsTest(SimpleTestCase):
    """SSO usernames such as "firstname.lastname" must be valid and routable."""

    def test_rule(self):
        for ok in ("vivek.gupta", "dr.a.kumar", "care-doctor", "abc", "a_b"):
            self.assertTrue(is_valid_username(ok), ok)
        for bad in (".vivek", "vivek.", "viv..ek", "ab", "vivek gupta", "vivek/x"):
            self.assertFalse(is_valid_username(bad), bad)

    def test_user_urls_accept_dots(self):
        url = reverse("users-detail", kwargs={"username": "vivek.gupta"})
        self.assertEqual(resolve(url).kwargs["username"], "vivek.gupta")
