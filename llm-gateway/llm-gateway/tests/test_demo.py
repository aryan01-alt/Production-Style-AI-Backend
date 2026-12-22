import re
def test_demo_page_loads_without_an_api_key(client):
    r = client.get("/demo")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "RAG Demo" in r.text
def test_demo_page_carries_a_matching_nonce_and_a_strict_policy(client):
    r = client.get("/demo")
    policy = r.headers["content-security-policy"]
    match = re.search(r"script-src 'nonce-([^']+)'", policy)
    assert match is not None
    nonce = match.group(1)
    assert f'<script nonce="{nonce}">' in r.text and f'<style nonce="{nonce}">' in r.text
    assert "__NONCE__" not in r.text
    for rule in ("default-src 'none'", "connect-src 'self'", "frame-ancestors 'none'", "base-uri 'none'"):
        assert rule in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert r.headers["x-content-type-options"] == "nosniff"
def test_the_nonce_is_new_for_every_request(client):
    first = client.get("/demo").headers["content-security-policy"]
    second = client.get("/demo").headers["content-security-policy"]
    assert first != second
def test_page_has_no_inline_event_handlers_or_style_attributes(client):
    html = client.get("/demo").text
    assert not re.search(r"\son[a-z]+\s*=", html)          # onclick=, onerror=, ...
    assert not re.search(r"<[a-z][^>]*\sstyle\s*=", html)  # style="..." is blocked by the policy