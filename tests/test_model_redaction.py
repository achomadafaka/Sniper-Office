import pytest
from sniper_office import launcher_diagnostics as launch, model_diagnostics as model
from sniper_office.model_diagnostics import detail

WITNESSES = [
    'OPENAI_API_KEY=short-secret', 'RH_API_KEY=short-secret', 'API key: short-secret',
    'client secret: short-secret', 'OPENAI_API_KEY="short-secret"',
    'HTTP_COOKIE: a=short-secret; b=second-secret', 'HTTP_AUTHORIZATION=Basic short-secret second-secret',
    'Authorization: Bearer\n short-secret\nError: denied',
    'HTTP_COOKIE: a=short-secret;\r\n\tb=second-secret\r\nError: denied',
]
PATHS = {'launcher-bytes': lambda text: launch.stderr_tail(text.encode()), 'launcher-str': launch.stderr_tail, 'model': detail}

@pytest.mark.parametrize('path', PATHS)
@pytest.mark.parametrize('text', WITNESSES)
def test_both_paths_use_one_redactor_and_keep_the_next_diagnostic(path, text):
    assert model.redact_text is launch.redact_text
    clean = PATHS[path](text)
    assert 'short-secret' not in clean and 'second-secret' not in clean
    assert ('Error: denied' in clean) or 'Error: denied' not in text      # a folded header does not swallow the line after it

@pytest.mark.parametrize('raw', ['api_key="prefix\\\"short-secret"', "api_key='prefix\\'short-secret'"])
def test_escaped_quotes_do_not_end_secret_redaction_early(raw):
    assert 'short-secret' not in detail(raw)

@pytest.mark.parametrize('quote', ['"', "'"])
def test_work_limit_does_not_expose_a_truncated_quoted_secret(quote):
    raw='api_key='+quote+('short-secret '*1000)+quote
    assert 'short-secret' not in detail(raw)
