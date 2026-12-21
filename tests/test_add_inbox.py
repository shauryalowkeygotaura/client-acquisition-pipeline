import add_inbox


def test_adding_keeps_the_other_inboxes_and_their_relays():
    old = [{"address": "a@gmail.com", "password": "x"}, {"address": "b@d.in", "password": "y", "smtp_host": "smtp.resend.com"}]
    assert add_inbox.merge(old, "c@gmail.com", "z") == [*old, {"address": "c@gmail.com", "password": "z"}]


def test_the_same_inbox_again_only_changes_its_password():
    old = [{"address": "A@gmail.com", "password": "x", "login": "l"}]
    assert add_inbox.merge(old, "a@gmail.com", "new") == [{"address": "A@gmail.com", "password": "new", "login": "l"}]
