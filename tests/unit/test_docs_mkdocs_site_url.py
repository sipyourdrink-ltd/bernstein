"""Keep MkDocs canonicals and sitemap on the published language and version."""

from pathlib import Path

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode


def test_site_url_uses_the_rtd_canonical_with_an_english_latest_fallback() -> None:
    config_path = Path(__file__).resolve().parents[2] / "mkdocs.yml"
    config = yaml.compose(config_path.read_text(encoding="utf-8"))
    assert isinstance(config, MappingNode)
    site_urls = [value for key, value in config.value if isinstance(key, ScalarNode) and key.value == "site_url"]
    assert len(site_urls) == 1
    site_url = site_urls[0]
    assert isinstance(site_url, SequenceNode) and site_url.tag == "!ENV"
    assert all(isinstance(item, ScalarNode) for item in site_url.value)
    assert [item.value for item in site_url.value] == [
        "READTHEDOCS_CANONICAL_URL",
        "https://docs.bernstein.run/en/latest/",
    ]
