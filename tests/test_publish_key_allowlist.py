from sniper_office import seat_publish as SP


def test_only_the_litellm_public_key_path_is_allowed():
    ok = 'lib/python3.13/site-packages/litellm/proxy/auth/public_key.pem'
    assert not SP._forbidden_name(ok)
    assert SP._forbidden_name('lib/python3.13/site-packages/other/public_key.pem')
    assert SP._forbidden_name('lib/python3.13/site-packages/litellm/proxy/auth/private.pem')
