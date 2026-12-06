"""Source scoring: configurable heuristics, in this order.

1. Denied domains score 0 (their findings never count).
2. Subject-specific primary source: the entity's own domain (`qdrant.tech` for Qdrant) or its own
   repository/organisation on a code host (`github.com/qdrant/...`). Primary for facts *about that entity*.
3. Configured domain rules (encyclopaedias, regulators, press, forums...).
4. Generic TLD hints (.gov, .edu).
5. Default score. Listicle-style paths ("best-", "top-", "-vs-") lose a penalty.

The thresholds are starting points to be calibrated with the benchmark (architecture §13).
"""

from __future__ import annotations

import re

from app.orchestration.state import SourceType
from app.research.config import ResearchConfig
from app.research.urls import host_of, path_segments, registrable_domain

CODE_HOSTS = frozenset({"github.com", "gitlab.com", "codeberg.org", "bitbucket.org"})


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _host_matches(host: str, domain: str) -> bool:
    domain = domain.lower().removeprefix("www.")
    return host == domain or host.endswith("." + domain)


def is_subject_primary(url: str, subject: str) -> bool:
    slug = _slug(subject)
    if len(slug) < 3:
        return False
    host = host_of(url)
    if host in CODE_HOSTS:
        segments = path_segments(url)
        return bool(segments) and slug in _slug(segments[0])
    label = registrable_domain(url).split(".")[0]
    return slug == _slug(label) or (len(slug) >= 5 and slug in _slug(label))


class SourceScorer:
    def __init__(self, config: ResearchConfig) -> None:
        self.config = config

    def classify(self, url: str, subject: str | None = None) -> tuple[SourceType, float]:
        host = host_of(url)
        cfg = self.config
        if any(_host_matches(host, d) for d in cfg.deny_domains):
            return SourceType.COMMUNITY, 0.0
        if subject and is_subject_primary(url, subject):
            return SourceType.PRIMARY, cfg.primary_score
        source_type, score = SourceType.UNKNOWN, cfg.default_score
        for rule in cfg.domain_rules:
            if _host_matches(host, rule.domain):
                source_type, score = rule.source_type, rule.score
                break
        else:
            if host.endswith(".gov") or ".gov." in host:
                source_type, score = SourceType.PRIMARY, cfg.primary_score
            elif host.endswith(".edu") or ".ac." in host:
                source_type, score = SourceType.REFERENCE, 0.75
        path = "/".join(path_segments(url))
        if any(marker in path for marker in cfg.low_quality_path_markers):
            score = max(score - cfg.low_quality_penalty, 0.0)
        return source_type, round(score, 3)
