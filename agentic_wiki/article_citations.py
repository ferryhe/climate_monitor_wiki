"""Bind explicit publication dates to the citations shown with the claim."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from calendar import monthrange
from datetime import date
from itertools import chain, pairwise

from climate_monitor.pdf_intake import _MONTH


# Match the list markers the chat renderer recognizes at the start of a line.
_LIST_MARKER = re.compile(r"(?:[-*+]|[0-9]+\.)[^\S\n]+")
ANSWER_CITATIONS = re.compile(r"(?:\[\d+(?:\s*[,，]\s*\d+)*\][ \t]*)+")
CLAUSE_BOUNDARY = re.compile(r"(?<=[。！？；;])(?=\s*\S)\s*|(?<=[.!?])(?:\s+|(?=[A-Z]))")
_LINK_OR_CODE = re.compile(r"`[^`\n]+`|\[\[[^\]\n]+\]\]|\[[^\]\n]+\]\((?:https?://|/)[^)\n]+\)")
_INLINE_OR_CITATION = re.compile(rf"{_LINK_OR_CODE.pattern}|(?P<citation>{ANSWER_CITATIONS.pattern})")
_INLINE_DISPLAY = re.compile(
    r"`(?P<code>[^`\n]+)`|\[(?P<label>[^\]\n]+)\]\((?:https?://|/)[^)\n]+\)|\*+|(?<!\w)_+|_+(?!\w)")
_SPANISH_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
    "septiembre", "octubre", "noviembre", "diciembre")
_SPANISH_MONTH = "(?:" + "|".join(_SPANISH_MONTHS) + ")"
_ORDINAL_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_LITERAL = (
    rf"(?:\d{{4}}-\d{{2}}(?:-\d{{2}})?|\d{{4}}/\d{{1,2}}/\d{{1,2}}|\d{{1,2}}/\d{{1,2}}/\d{{4}}"
    rf"|(?:\d{{4}}\s*年\s*)?\d{{1,2}}\s*月(?:\s*\d{{1,2}}\s*[日号])?|\d{{1,2}}\s*[日号]"
    rf"|(?:\d{{1,2}}\s+de\s+)?{_SPANISH_MONTH}(?:\s+del?\s+\d{{4}})?"
    rf"|{_ORDINAL_DAY}\s+(?:of\s+)?{_MONTH}\.?(?:\s+\d{{4}})?"
    rf"|{_MONTH}\.?(?:\s+{_ORDINAL_DAY}(?!\d)(?:,?\s+\d{{4}})?|\s+\d{{4}})?)"
)
_CHINESE_DATE_FIELD = r"(?:正式)?(?:发布日期|出版日期|发表日期)"
_PUBLICATION = (
    r"(?:\b(?:published|fecha de publicaci[oó]n|publicad[oa]|se public[oó])\b"
    rf"|{_CHINESE_DATE_FIELD}|发布|出版|发表)"
)
_DOCUMENT = r"(?:article|paper|report|study|publication|document)"
_CURRENT_DOCUMENT = rf"(?:the|this)\s+{_DOCUMENT}"
_CHINESE_CURRENT_DOCUMENT = r"(?:这份|这篇|本|该)?(?:报告|文章|研究|论文|文件)"
_PERFECT_AUXILIARY = r"(?:has|had)\s+been"
_DOCUMENT_RELEASE = rf"(?:was|is|{_PERFECT_AUXILIARY})\s+(?:released|issued|made public)"
_DATE_FIELD_WORDS = r"(?:official\s+)?(?:(?:publication|release|issue) date|date of (?:publication|release|issue))"
_DATE_CONNECTOR = r"[ \t]*[:：]?[ \t]*(?:(?:is|was|on|in|the|en|el|es|fue)\s+|[于在为為]\s*)*"
_DATE_VALUE = rf"(?P<literal>{_LITERAL})(?![A-Za-z\d/-])"
_AFTER_PUBLICATION = re.compile(
    rf"{_PUBLICATION}{_DATE_CONNECTOR}{_DATE_VALUE}", re.I)
_AFTER_DOCUMENT_RELEASE = re.compile(
    rf"\b(?P<subject>it|{_CURRENT_DOCUMENT})\s+{_DOCUMENT_RELEASE}\b{_DATE_CONNECTOR}{_DATE_VALUE}", re.I)
_DATE_FIELD_LABEL = re.compile(rf"\b{_DATE_FIELD_WORDS}\b|{_CHINESE_DATE_FIELD}", re.I)
_ENGLISH_FIELD = rf"\b{_DATE_FIELD_WORDS}\b(?:\s+(?:for|of)\s+(?P<owner>.+?))?"
_CHINESE_FIELD = rf"(?:(?P<owner>.+?)的\s*)?{_CHINESE_DATE_FIELD}"
_FIELD_DIVIDER = r"[-–—:：]"
_FIELD_DATE_PREFIX = re.compile(
    _ENGLISH_FIELD +
    rf"\s*(?:{_FIELD_DIVIDER}\s*|(?:(?:is|was)\s+)?(?:(?:on|in)\s+)?(?:the\s+)?)$", re.I)
_FIELD_DATE_SUFFIX = re.compile(
    rf"(?:\s*[,，]?\s*(?:is|was|marks)\s+|\s*{_FIELD_DIVIDER}\s*)"
    rf"(?P<negative>not\s+)?(?:(?P<lead>the|its|[^.!?;]+?['’]s)\s+)?{_ENGLISH_FIELD}\s*",
    re.I)
_CHINESE_FIELD_PREFIX = re.compile(rf"\s*{_CHINESE_FIELD}\s*{_FIELD_DIVIDER}?\s*(?:是|为|為)?\s*")
_CHINESE_FIELD_SUFFIX = re.compile(rf"\s*(?:(?P<negative>不)?(?:是|为|為)|{_FIELD_DIVIDER})\s*{_CHINESE_FIELD}\s*")
_SHORT_ARTICLE_DATE = re.compile(rf"^\s*(?:for\s+{_CURRENT_DOCUMENT}\s*,\s*)?{_DATE_VALUE}[.!?]?\s*$", re.I)
_BEFORE_PUBLICATION = re.compile(
    rf"{_DATE_VALUE}\s*(?:[，,]?\s*(?:{_CURRENT_DOCUMENT}|it) was\s+)?"
    r"(?=(?:正式)?(?:发布|出版|发表)|se public[oó]\b|published\b)", re.I)
_BEFORE_DOCUMENT_RELEASE = re.compile(
    rf"{_DATE_VALUE}\s*[,，]?\s+(?P<subject>it|{_CURRENT_DOCUMENT})\s+{_DOCUMENT_RELEASE}\b", re.I)
_PUBLICATION_HEADING = re.compile(
    rf"(?:{_DATE_FIELD_WORDS}(?:\s+(?:for|of)\s+{_CURRENT_DOCUMENT})?|fecha de publicaci[oó]n|{_CHINESE_DATE_FIELD})"
    r"\s*[:：]?", re.I)
_LABELLED_VALUE = re.compile(rf"^\s*{_DATE_VALUE}", re.I)
_FINITE_AUXILIARY = rf"(?:is|are|was|were|{_PERFECT_AUXILIARY})"
_UNCERTAIN_PREFIX = re.compile(
    r"(?=(?:\b(?:(?P<negation>not|never|\w+n['’]t)|(?P<modal>may|might|could)|whether|possibly|unconfirmed|no|si|quiz[aá]s)\b"
    r"[^.!?;]{0,28}|(?:未确认|无法确认|不能确认|可能|并非|未)[^。！？；]{0,14}|不是\s*[在于]?\s*)$)", re.I)
_EXCLUDED_NOMINAL = r"not\s+(?:the|an?|this|that|its|their)\s+"
_CHINESE_EXCLUDED_NOMINAL = (
    rf"(?:并非|而非|不是)\s*(?=(?:其|配套|随附)?(?:{_CHINESE_CURRENT_DOCUMENT}|数据集|附件|附录|简报|摘要))")
_ASIDE_START = rf"(?:(?:which|who|whose)\b|(?:and\s+)?{_EXCLUDED_NOMINAL})"
_CLOSED_ENGLISH_ASIDE = (
    r"(?:,\s*[A-Za-z][^,;.!?\n]*,|\(\s*[A-Za-z][^()\n]*\)"
    r"|(?P<modifier_dash>[–—])\s*[A-Za-z][^–—\n]*(?P=modifier_dash))")
_INCIDENTAL_ASIDE = re.compile(
    rf",\s*{_ASIDE_START}[^,;.!?\n]+,|\(\s*(?:{_ASIDE_START}|{_CHINESE_EXCLUDED_NOMINAL})[^()\n]+\)"
    rf"|(?P<dash>[–—])\s*{_ASIDE_START}[^–—\n]+(?P=dash)"
    rf"|\band\s+{_EXCLUDED_NOMINAL}[\w'’-]+(?:[ \t]+[\w'’-]+)*?(?=[ \t]+{_FINITE_AUXILIARY}\b)"
    rf"|（\s*{_CHINESE_EXCLUDED_NOMINAL}[^（）\n]+）|，\s*{_CHINESE_EXCLUDED_NOMINAL}[^，。；！？\n]+，"
    rf"|{_CLOSED_ENGLISH_ASIDE}(?=\s*{_FINITE_AUXILIARY}\b)", re.I)
_DATE_ASIDE_SEPARATOR = r"[-,，–—]"
_UNCERTAIN_SUFFIX = re.compile(
    rf"^\s*(?:{_DATE_ASIDE_SEPARATOR}|[(（])?\s*(?:(?:(?:is|was)\s+)?(?:unconfirmed\b|not (?:confirmed|verified)\b)"
    r"|sin confirmar\b|未确认|未证实)", re.I)
_TRAILING_DATE_ASIDE = re.compile(
    rf"\s*(?:(?P<parenthetical>\([^()\n]+\)|（[^（）\n]+）)"
    rf"|{_DATE_ASIDE_SEPARATOR}\s*[^,，.!?;。！？；\n]+)[\s.!?;。！？；]*")
_OTHER_DOCUMENT = re.compile(rf"\b(?:another|(?:(?:a|an|the|this) )?(?:different|other|separate|earlier|previous))\s+{_DOCUMENT}\b", re.I)
_RELATED_MATERIAL = re.compile(r"\b(?:data\s*set|appendix|annex|supplement)\b", re.I)
_RELATED_SUBJECT = re.compile(r"^\s*(?:(?:the|an?|this)\s+)?(?:(?:accompanying|underlying|supplementary)\s+)?"
    r"(?:data\s*set|appendix|annex|supplement)\b", re.I)
_ENGLISH_PUBLICATION = r"\b(?:publish(?:ed|ing)?|releas(?:ed|e)|issu(?:ed|e)|made public)\b"
_AFTER_CURRENT_OBJECT = re.compile(
    rf"{_ENGLISH_PUBLICATION}\s+{_CURRENT_DOCUMENT}\b{_DATE_CONNECTOR}{_DATE_VALUE}", re.I)
_PUBLICATION_VERB = r"(?:published|released|issued|made public)"
_PUBLIC_APPEARANCE = (r"(?:first\s+)?(?:(?:come(?:s)?|came)\s+out|appear(?:ed|s)?|"
    r"(?:become(?:s)?|became|was made)\s+(?:publicly available|available (?:to the public|online)))")
_EVIDENCE_QUESTION_NOUN = r"(?:the|its|their|all|some|both)\s+[A-Za-z][\w-]*(?:[ \t]+[A-Za-z][\w-]*){0,2}"
_EVIDENCE_QUESTION_VERB = r"(?:[A-Za-z][\w-]*(?:ed|s)|sought|took|gave|held|met)"
_SEPARATE_EVIDENCE_QUESTION = re.compile(
    rf"\s+whether\s+(?:(?P<active_subject>it|they|{_EVIDENCE_QUESTION_NOUN})"
    rf"\s+(?!(?:is|was|has|does)\b){_EVIDENCE_QUESTION_VERB}\s+(?!(?:it|them|this|that|these|those|so)\b)[A-Za-z].*"
    rf"|(?P<passive_subject>{_EVIDENCE_QUESTION_NOUN})\s+(?:is|are|was|were)\s+[A-Za-z][\w-]*ed(?:\s+.*)?)", re.I)
_SOURCE_QUESTION_TIME_LINK = re.compile(
    r"\s+(?P<connector>before|after|during|in|on|within|since|until|by|when|while)\s+", re.I)
_SOURCE_QUESTION_TIME_NOUN = re.compile(
    rf"(?:{_LITERAL}|(?:[\w’-]+\s+)*(?:publication|release|issuance|days?|weeks?|months?|years?|period|time))",
    re.I)
_SOURCE_QUESTION_TIME_CLAUSE = re.compile(
    rf"(?:[A-Za-z][\w'’-]*[ \t]+)+?(?:{_FINITE_AUXILIARY}|[A-Za-z][\w-]*(?:ed|s))\b(?:[ \t]+.+)?",
    re.I)
_QUESTION_CONJUNCTION = r"\b(?:and|or|but)\b"
_QUESTION_SPLIT = re.compile(rf"(\s+{_QUESTION_CONJUNCTION}\s+)", re.I)
_QUESTION_COORDINATION = re.compile(rf"{_QUESTION_CONJUNCTION}|\bwhether\b", re.I)
_SOURCE_DATE_QUESTION = re.compile(
    rf"{_ENGLISH_PUBLICATION}|\b{_PUBLIC_APPEARANCE}\b|"
    r"\b(?:date[ds]?|dating|days?|months?|years?|time|timing|timeframe|deadline|when|then|before|after|during|"
    r"publication|release[ds]?|issuance|correct|(?:occur|happen|confirm|verif|corroborat|establish|schedul|accurat)\w*)\b",
    re.I)
_ADDITIVE_MARKER = re.compile(r"\bnot[ \t]+only\b", re.I)
_PUBLICATION_ADDITION = re.compile(
    rf"{_ADDITIVE_MARKER.pattern}(?=[ \t]+(?:been[ \t]+)?(?:{_PUBLICATION_VERB}|{_PUBLIC_APPEARANCE})\b)", re.I)
_PUBLICATION_DATE_ASIDE = re.compile(
    rf"(?P<verb>\b{_PUBLICATION_VERB}\b)(?P<aside>{_CLOSED_ENGLISH_ASIDE})"
    rf"(?={_DATE_CONNECTOR}{_DATE_VALUE})", re.I)
_FINITE_DATE_PREDICATE = re.compile(
    rf"\b{_FINITE_AUXILIARY}(?:\s+(?:{_PUBLICATION_VERB}|{_PUBLIC_APPEARANCE})"
    rf"{_DATE_CONNECTOR})?\s*$", re.I)
_COORDINATED_DATE_PREDICATE = re.compile(
    rf"\b(?:and|but)\s+(?:(?:{_CURRENT_DOCUMENT}|it)\s+)?{_FINITE_DATE_PREDICATE.pattern}", re.I)
_DATE_QUESTION_WORDS = r"(?:when|(?:what|which)\s+(?:day|date|month|year))"
_PUBLISHER_SUBJECT = r"(?:(?:the|this|an?)\s+[\w'-]+|(?-i:[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*){0,5})|it|they)"
_NAMED_ACTIVE_PREFIX = re.compile(rf"{_PUBLISHER_SUBJECT}\s+{_PUBLICATION_VERB}\s+[\x22\u201c\u2018\u00ab']?\s*", re.I)
_PUBLICATION_QUESTION = re.compile(
    rf"\b(?:{_DATE_QUESTION_WORDS}\b.{{0,100}}\b{_PUBLICATION_VERB}|{_DATE_FIELD_WORDS})\b"
    rf"|(?:{_CHINESE_DATE_FIELD}|何时(?:发布|出版|发表)|fecha de publicaci[oó]n)", re.I)
_APPEARANCE_QUESTION = re.compile(
    rf"\b{_DATE_QUESTION_WORDS}\s+(?:(?:did|does|will)\s+)?[\x22'“‘«《\[]?\s*(?:{_CURRENT_DOCUMENT}|it)"
    rf"\s*[\x22'”’»》\]]?\s+{_PUBLIC_APPEARANCE}\b", re.I)
_APPEARANCE_BEFORE_DATE = re.compile(rf"\b{_PUBLIC_APPEARANCE}\b{_DATE_CONNECTOR}$", re.I)
_APPEARANCE_AFTER_DATE = re.compile(
    rf"\s*[,，]?\s*(?P<subject>.+?)\s+(?P<negative>(?:did\s+not|didn['’]t|never)\s+)?{_PUBLIC_APPEARANCE}\b"
    r"\s*(?=$|[,，.;。；!?]|(?:and|but|while)\b)", re.I)
_SPOKEN_ARTICLE_SUBJECT = re.compile(rf"{_CURRENT_DOCUMENT}|it", re.I)
_VISIBLE_DATE = re.compile(rf"(?<![A-Za-z\d/-]){_DATE_VALUE}", re.I)
_SEPARATOR = re.compile(CLAUSE_BOUNDARY.pattern + r"|,?\s+\b(?:and|but)\s+(?=(?:the|this|it|its|an?)\s)", re.I)
_COORDINATOR = re.compile(r"(?:,?\s+\b(?:and|but|while|whereas)\s+|,\s+|，\s*(?:(?:而|但)\s*)?)", re.I)
_SUBJECT_JOIN = re.compile(r",?\s+\b(?P<link>and|but|while|whereas)\s+(?=(?:the|this|it|its|an?)\s)", re.I)
_FRONT_CONTRAST = re.compile(r"\s*(?P<link>while|whereas)\s+", re.I)
_CLAUSE_SUBJECT = re.compile(r"(?:the|this|that|a|an|it|its|on|in)\b|[\x22“‘«']", re.I)
_RELATIVE_CLAUSE = r"(?:\s*,\s*which\s+|\s+that\s+)"
_PRONOUN_BEFORE_PUBLICATION = re.compile(rf"\bit\s+(?:was|is|{_PERFECT_AUXILIARY})\s*$", re.I)
_CURRENT_DATE_SUBJECT = re.compile(rf"\b(?:{_CURRENT_DOCUMENT}|it)\b|{_CHINESE_CURRENT_DOCUMENT}", re.I)
_OTHER_DATE_PURPOSE = re.compile(
    r"\b(?:revised|updated|revision date|update date|held|scheduled|took place|deadline)\b|修订|更新|举行|举办|召开", re.I)
_PUBLICATION_COMPARISON = re.compile(r"\b(?:before|after|earlier than|later than)\b|早于|晚于|之前|之后", re.I)


@dataclass(frozen=True)
class PublicationSource:
    title: str
    identity: tuple[str | None, str | None]
    date: str | None
    summary: str = ""
    event_fields: tuple[str, ...] = ()
    change_dates: tuple[tuple[str, str], ...] = ()
    change_note: str = ""


_ARTICLE_ENGLISH_WH = r"\b(?:when|what|which|who|where|why|how)\b"
_ARTICLE_CHINESE_TIME = r"(?:何时|何時|什么时候|什麼時候|哪天|哪一天|什么时间|什麼時間|[几幾]月[几幾][日号號])"
_ARTICLE_DATE_LABEL = (
    r"(?:\b(?:publication|release|update|revision) dates?\b|"
    r"\bdates? of (?:publication|release|(?:the |its )?(?:last |latest )?(?:updates?|revisions?))\b"
    r"|发布日期|发表日期|更新日期|修订日期|修訂日期|fecha de (?:publicación|actualización|revisión))"
)
_ARTICLE_INTERROGATIVE = re.compile(
    rf"{_ARTICLE_ENGLISH_WH}|\b(?:cuándo|qué|cuál|cómo|quién|dónde)\b|{_ARTICLE_CHINESE_TIME}"
    r"|如何|怎么|怎麼|为什么|為什麼|什么|什麼|哪[些个種种]", re.I)
_ARTICLE_QUESTION_CLAUSES = re.compile(
    rf"[?!;。？！；\n]+|(?:[,，.]\s*|\s+(?:and|or)\s+)(?={_ARTICLE_ENGLISH_WH})", re.I)
_QUESTION_AUXILIARIES = r"(?:is|was|are|were|do|does|did|has|have|had|can|could|will|would)"
_ARTICLE_TIME_HEAD = re.compile(
    rf"(?:when(?:\s+exactly)?(?:\s+(?:and\s+\w+\s+)?{_QUESTION_AUXILIARIES}\b|$)|how recently\b"
    rf"|(?:what|which)\s+(?:(?:dates?|days?|months?|years?|time)(?=\s+(?:{_QUESTION_AUXILIARIES}|of|exactly)\b|$)"
    rf"|(?:is|was|are|were)\s+(?:(?:the|its)\s+)?(?:dates?\b|{_ARTICLE_DATE_LABEL}))"
    rf"|cuándo\b|cuál\s+(?:es|fue)\s+(?:la\s+)?{_ARTICLE_DATE_LABEL}|{_ARTICLE_CHINESE_TIME})", re.I)
_ARTICLE_DATE_LOOKUP = re.compile(_ARTICLE_DATE_LABEL, re.I)
_ARTICLE_DATE_ROLE = re.compile(
    rf"(?P<publication_date>\b(?:{_PUBLICATION_VERB}|publication(?:_date)?|release[ds]?|came out|publicaci[oó]n)\b|出版|发表|發布|发布)"
    r"|(?P<updated_date>\b(?:updat(?:e[ds]?|ing)|updated_date|actualizaci[oó]n)\b|更新)"
    r"|(?P<revision_date>\b(?:revis(?:e[ds]?|ing|ions?)|revision_date|revisi[oó]n)\b|修订|修訂)", re.I)
_ARTICLE_VERSION_STATUS = re.compile(
    r"(?P<revision_date>\b(?:unchanged\s+since|only\s+(?:version|edition)\s+of)\b"
    r"|(?:以来|以來)\s*(?:一直\s*)?(?:未|没有|沒有)(?:发生|發生)?(?:任何)?(?:变更|變更|改变|改變|变化|變化|改动|改動)"
    r"|(?:唯一|仅有|僅有)(?:一(?:个|個))?版本)", re.I)
_ARTICLE_STABILITY_DATE = re.compile(
    rf"\s*(?:(?:the|this|that)\s+{_DOCUMENT}|it)\s+"
    r"(?:(?:has|had)\s+(?:remained|stayed|been)|remained|stayed|is|was)\s+"
    rf"(?P<revision_date>unchanged\s+since)\s+(?:(?P<latest>its\s+(?:last|latest)\s+revision)\s+on\s+)?{_DATE_VALUE}"
    r"[\s.!?。！？;；]*", re.I)
_DATE_NEGATED_PREDICATE = re.compile(
    r"(?:\b(?:not(?!\s+(?:only|merely|just|simply)\b)|never|\w+n['’]t)"
    r"(?:\s+(?:yet|ever|[\w-]+ly|be|been|have|had|the|an?|on|in))*\s*$"
    r"|(?:并未|並未|尚未|未曾|未|并非|並非|不是|没有|沒有)\s*(?:在|于|於)?\s*$)", re.I)
_ARTICLE_DATE_CONTRAST = re.compile(
    r"\s*[,，]?\s*(?:(?P<negative>rather than|而非)|but|而是)"
    r"(?:\s+(?:actually|instead|it|was|is|not|on|in)|\s*[在于於])*\s*", re.I)
_ARTICLE_DATE_LINK = re.compile(
    rf"[\s:：,，]*(?:date\b\s*[:：]?\s*|日期\s*[:：]?\s*[是为為]?\s*)?"
    rf"(?:(?:is|was)\s+)?(?:(?:just\s+)?not\s+)?(?:(?:on|in|dated)\s+)?"
    rf"(?:(?:在|于|於|是|更新于|新修訂於|首次|初次)\s*|(?:是|为|為)?{_CHINESE_CURRENT_DOCUMENT}的?\s*)?"
    r"(?:(?P<before>before|之前|以前)|(?P<after>after|之后|之後|以后|以後))?"
    r"\s*(?:the\s+)?(?:date of\s+)?\s*", re.I)
_ARTICLE_DATE_LINK_ASIDE = re.compile(r"^\s*[,，]\s*(?:with|without|according to)\s+[^,，;\n]+[,，]\s*", re.I)
_ARTICLE_OCCURRENCE_ROLE = re.compile(
    rf"(?P<publication_date>\b{_PUBLICATION_VERB}\b|出版|发表|發布|发布)"
    r"|(?P<updated_date>\bupdated\b|更新)|(?P<revision_date>\brevised\b|修订|修訂)", re.I)
_ARTICLE_FACT_AUXILIARY = r"(?:(?:is|was|are|were|do|does|did|has|have|had)(?:n['’]t)?|be|been)"
_ARTICLE_OCCURRENCE_AUXILIARY = re.compile(
    rf"\b{_ARTICLE_FACT_AUXILIARY}\s+(?:(?:already|ever|[\w-]+ly)\s+)*$|(?:已经|已經|曾经|曾經|曾|已)\s*$", re.I)
_ARTICLE_OTHER_OBJECT = re.compile(
    rf"\s+(?:the|its|their|our|an?)\s+(?!(?:{_DOCUMENT}|date|day|week|month|year|next|following|same)\b)[\w-]+"
    rf"|了(?!{_CHINESE_CURRENT_DOCUMENT}|日期)\w+", re.I)
_ARTICLE_RESEARCH_CHANGE = re.compile(
    r"\b(?:(?:revisions?|updates?)\s+(?:to|of)|revising|updating)\s+"
    r"(?:(?:the|its|their)\s+)?(?:[a-z][\w-]*\s+){0,2}(?:models|methods|assumptions|estimates|projections|datasets)\b", re.I)
_ARTICLE_DATE_KEYS = re.compile(r'"(?:publication|updated|revision)_date(?:_confirmed)?"\s*:', re.I)
_PUBLICATION_ARTIFACT = re.compile(r"\s+(?!(?:dates?|is|are|was|were|has|had|will|occurred|took)\b)[a-z][\w-]*\b", re.I)
_DOCUMENT_DETERMINER = re.compile(r"\b(?:the|this|that|a)\s*$", re.I)
_TOPIC_UPDATE = re.compile(r"\s+(?:on|about|concerning)\s+", re.I)
_ARTICLE_DIRECT_SUBJECT = rf"(?:(?:the|this|that)\s+{_DOCUMENT}|it|(?:the|its)\s+publisher)"
_ARTICLE_CLAIM_JOIN = re.compile(r",?\s+\b(?:and|but|yet|while|whereas|although|(?:even\s+)?though)\s+|，\s*(?:(?:但是?|而|并且|並且)\s*)?", re.I)
_ARTICLE_EXPLICIT_SUBJECT = re.compile(rf"\b(?:the|this|that)\s+{_DOCUMENT}\b|{_CHINESE_CURRENT_DOCUMENT}", re.I)
_ARTICLE_PROOF_ASIDE = re.compile(rf"{_INCIDENTAL_ASIDE.pattern}|（[^（）\n]+）", re.I)
_ARTICLE_ASIDE_OWNER = re.compile(rf"(?:\b(?:{_CURRENT_DOCUMENT}|it)|{_CHINESE_CURRENT_DOCUMENT})\s*$", re.I)
_ARTICLE_ADVERB = r"(?:last|first|most recently|already|ever|just|not|only|never)"
_ARTICLE_REDUCED_PREDICATE = re.compile(rf"(?:{_ARTICLE_ADVERB}\s+)*(?:{_PUBLICATION_VERB}|updated|revised)\b", re.I)
_OTHER_SUBJECT_DATE_RANGE = re.compile(
    rf"\b(?:between\s+(?P<between>{_LITERAL})\s+and|from\s+(?P<from>{_LITERAL})\s+to)"
    rf"\s+{_LITERAL}(?=[\s.!?。！？;；]*$)", re.I)
_ARTICLE_CHINESE_PREDICATE = re.compile(
    rf"(?:(?:[于於在]\s*)?{_LITERAL}\s*(?:首次|初次)?\s*)?(?:发表|發布|发布|出版|更新|修订|修訂)", re.I)
_ARTICLE_CLAIM_PRELUDE = re.compile(
    rf"[\s,，]*(?:(?:yes|no)[,，]\s*)?(?:(?:and|but)\s+)?"
    rf"(?:(?:[\x22'“«《]?{_ARTICLE_DIRECT_SUBJECT}[\x22'”»》]?(?:['’]s)?|its|the)\s+)?"
    rf"(?:(?:{_ARTICLE_FACT_AUXILIARY}|{_ARTICLE_ADVERB})\s+)*"
    rf"(?:date of (?:the )?)?"
    rf"(?:[《]?(?:{_CHINESE_CURRENT_DOCUMENT}|the report)[》]?的?\s*)?"
    r"(?:(?:最近一次|已经|已經|曾经|曾經|曾|已|并未|並未|尚未|从未|從未|未曾|未|不是|没有|沒有)\s*)?"
    r"(?:在|于|於)?\s*", re.I)
_ARTICLE_CLAIM_TAIL = re.compile(
    rf"\s*(?:date|日期|过|過)?(?:\s+(?:for|of)\s+{_ARTICLE_DIRECT_SUBJECT})?[\s.!?。！？;；]*", re.I)


def requests_article_dates(question, title=""):
    """Look at the main interrogative in each question, not at incidental time words."""
    if title:
        question = re.sub(re.escape(title), "", question, flags=re.I)
    for clause in _ARTICLE_QUESTION_CLAUSES.split(question):
        if head := _ARTICLE_INTERROGATIVE.search(clause):
            if _ARTICLE_TIME_HEAD.match(clause[head.start():].strip()):
                return True
            prefix = clause[:head.start()]
            if (head.group().casefold() == "when" and re.search(r"\b(?:know|tell me|check|confirm|verify)\s*$", prefix, re.I)
                    or head.group() in {"什么", "什麼"} and re.search(rf"{_ARTICLE_DATE_LABEL}\s*[是为為]?\s*$", prefix)):
                return True
        elif _ARTICLE_DATE_LOOKUP.search(clause):
            return True
    return False


def requests_article_change_note(question):
    return bool(re.search(r"\b(?:what (?:changed|was changed)|changes? (?:since|in|made)|change note)\b"
        r"|改了什么|改了什麼|变更说明|變更說明|哪些(?:改动|变化|變化)|哪些(?:地方)?(?:修改|修订|修訂)", question, re.I))


@dataclass(frozen=True)
class PublicationClaim:
    references: tuple[str, ...]
    bound: tuple[str, ...]
    subject: str
    date: str | None
    date_span: tuple[int, int]
    statement_span: tuple[int, int]
    named_references: tuple[str, ...]


def _list_body_offset(line):
    marker = _LIST_MARKER.match(line)
    return marker.end() if marker else 0


def _reference_spans(answer):
    """Yield original offsets and actual bracket references per rendered line or table cell."""
    in_code = False
    for row in re.finditer(r"(?m)^[^\n]+", answer):
        text = row[0]
        if text.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        cells = re.finditer(r"(?<=\|)[^|]+(?=\|)", text) if text.strip().startswith("|") and text.strip().endswith("|") else [row]
        for cell in cells:
            offset = row.start() + cell.start() if cell is not row else row.start()
            scan = _LINK_OR_CODE.sub(lambda token: token[0].replace("[", " ").replace("]", " "), cell[0])
            start = 0
            for citation in ANSWER_CITATIONS.finditer(scan):
                yield offset + start, offset + citation.start(), tuple(re.findall(r"\d+", citation[0])), offset + citation.end()
                start = citation.end()
            if scan[start:].strip():
                yield offset + start, offset + len(scan), (), offset + len(scan)


def _cited_spans(answer):
    for start, end, numbers, _ in _reference_spans(answer):
        if numbers:
            yield start, end, numbers


def cited_article_claims(answer):
    from .wiki_agent import _strip_markdown

    claims = {}
    for start, end, numbers in _cited_spans(answer):
        claim = _strip_markdown(answer[start:end])
        # A sentence-final reference may support a run of sentences on the same line.
        if claim and claim[-1] not in ".!?;。！？；":
            claim = CLAUSE_BOUNDARY.split(claim)[-1]
        if claim:
            for number in numbers:
                claims.setdefault(number, []).append(claim)
    return {index: "\n".join(fragments) for index, fragments in claims.items()}


def approved_publication_date(record):
    """Use the approved source date's public width, never a month sort key."""
    metadata = record.get("date_metadata") or record
    if metadata.get("content_date_basis") == "publication_date":
        value, precision = metadata.get("content_date"), metadata.get("content_date_precision")
    else:
        proof = record.get("publication_date_evidence")
        if not isinstance(proof, dict):
            return None
        value = record.get("publication_date")
        precision = proof.get("source_date_precision", proof.get("date_precision"))
    return _typed_date(value, precision)


def _typed_date(value, precision):
    if isinstance(value, str):
        if precision == "month" and re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", value):
            return value[:7]
        if precision == "day" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return value
    return None


def approved_pdf_publication_month(record, path):
    if (path.startswith("wiki/registry-source-observation-pdf-article-occurrence-")
            and record.get("published_candidate_sha256")):
        value = approved_publication_date(record)
        if len(value or "") == 7:
            return value
    return None


def _calendar_literal(text):
    from climate_registry.owner_checks import _dates

    chinese = re.fullmatch(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月(?:\s*(\d{1,2})\s*[日号])?", text)
    spanish = re.fullmatch(rf"(?:(\d{{1,2}})\s+de\s+)?({_SPANISH_MONTH})(?:\s+del?\s+(\d{{4}}))?", text, re.I)
    try:
        if re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", text):
            return _dates(text, strict=True)["start_date"]
        if re.fullmatch(r"\d{1,2}\s*[日号]", text):
            return "---" + f"{int(text[:-1]):02d}"
        if "/" in text:
            first, second, third = map(int, text.split("/"))
            if len(text.split("/", 1)[0]) == 4:
                return date(first, second, third).isoformat()
            if (first > 12) != (second > 12):
                return date(third, min(first, second), max(first, second)).isoformat()
            return None  # Slash dates with two possible months do not prove a specific day.
        if chinese or spanish:
            year, month, day = chinese.groups() if chinese else (
                spanish[3], _SPANISH_MONTHS.index(spanish[2].casefold()) + 1, spanish[1])
            value = date(int(year or 2000), int(month), int(day or 1)).isoformat()
            value = value if day else value[:7]
            return value if year else "-" + value[4:]
        without_year = not re.search(r"\d{4}$", text)
        value = _dates(re.sub(r"\s+of\s+", " ", text.replace(".", "")) + (" 2000" if without_year else ""),
            strict=True)["start_date"]
        return "-" + value[4:] if without_year and value else value
    except ValueError:
        return None


def publication_source(record, title="", summary=""):
    metadata = record.get("date_metadata") or record
    checked = metadata.get("source_dates")
    checked = checked if isinstance(checked, dict) else {}
    change_dates = []
    for kind in ("updated_date", "revision_date"):
        proof = checked.get(kind)
        proof = proof if isinstance(proof, dict) else {}
        date = _typed_date(proof.get("value"), proof.get("precision"))
        if date is None and metadata.get("content_date_basis") == kind:
            date = _typed_date(metadata.get("content_date"), metadata.get("content_date_precision"))
        if date:
            change_dates.append((kind, date))
    return PublicationSource(title or record.get("document_title") or record.get("title") or "",
        (record.get("canonical_url") or record.get("document_id") or record.get("path"),
         record.get("published_candidate_sha256") or record.get("candidate_sha256")),
        approved_publication_date(record), summary, change_dates=tuple(change_dates),
        change_note=metadata["change_note"] if isinstance(metadata.get("change_note"), str) else "")


def _title_expression(titles):
    return "|".join(r"\s+".join(map(re.escape, title.split()))
        for title in sorted(titles, key=lambda title: (-len(title), title)))


def _named_release_patterns(title_pattern):
    if not title_pattern:
        return ()
    subject = rf"(?:(?:{_CURRENT_DOCUMENT})\s+)?[\"“‘'«]?(?P<named>{title_pattern})[\"”’'»]?"
    predicate = rf"(?:was|is|{_PERFECT_AUXILIARY})\s+(?:first\s+)?{_PUBLICATION_VERB}"
    active_object = rf"\b{_PUBLICATION_VERB}\s+{subject}"
    # A simple grammatical subject keeps a leading date from attaching to reported speech.
    return (
        re.compile(rf"(?:^|(?<=[.!?;。！？；]))[ \t]*(?:[-+*>#]+\s+)?{subject}\s+{predicate}\b{_DATE_CONNECTOR}{_DATE_VALUE}", re.I),
        re.compile(rf"(?<![\w-]){subject}{_RELATIVE_CLAUSE}{predicate}\b{_DATE_CONNECTOR}{_DATE_VALUE}", re.I),
        re.compile(rf"{_DATE_VALUE}\s*[,，]?\s+{subject}\s+{predicate}\b", re.I),
        re.compile(rf"{_DATE_VALUE}\s*[,，]\s+{_PUBLISHER_SUBJECT}\s+{active_object}(?=\s*(?:[,.;!?。！？；]|$))", re.I),
        re.compile(rf"{active_object}{_DATE_CONNECTOR}{_DATE_VALUE}", re.I),
    )


def _visible_fragment(fragment):
    # Like the renderer, expose the literal code and link labels without interpreting markup inside code.
    def display(token):
        visible = token["code"] or token["label"]
        return " " + visible.ljust(len(token[0]) - 1) if visible else " " * len(token[0])

    return _INLINE_DISPLAY.sub(display, fragment)


def _uncertain_date_prefix(prefix):
    # A qualifier in a competing subject or an earlier predicate does not qualify the date predicate.
    prefix = _INCIDENTAL_ASIDE.sub(" ", prefix)
    for match in _UNCERTAIN_PREFIX.finditer(prefix):
        if match["modal"] and _FINITE_DATE_PREDICATE.search(prefix, match.end("modal")):
            continue
        if match["negation"] and (_ADDITIVE_MARKER.match(prefix, match.start())
                or _COORDINATED_DATE_PREDICATE.search(prefix, match.end("negation"))):
            continue
        return True
    return False


def _other_subject(text):
    if related := _RELATED_SUBJECT.match(text):
        kind = related[0].casefold()
        return "dataset" if re.search(r"data\s*set$", kind) else kind.split()[-1]
    if document := _OTHER_DOCUMENT.match(text):
        return re.sub(r"^(?:an?|the|this|another)\s+", "", document[0].casefold())
    return ""


def _other_reference(text):
    subject = _other_subject(text)
    if not subject:
        return None
    historical = subject.startswith(("earlier ", "previous "))
    label = _RELATED_SUBJECT.match(text) or _OTHER_DOCUMENT.match(text)
    remainder = " ".join(text[label.end():].casefold().split())
    # The antecedent keeps its full topic when a date is stated with a pronoun.
    if historical or remainder.startswith(("on ", "about ", "for ", "called ", "named ")):
        parts = re.split(r"\b(?:covers|examines|addresses|discusses)\s+", remainder, maxsplit=1)
        topic = parts[0].strip() or ("on " + parts[1].strip() if historical and len(parts) == 2 else "")
        return subject, topic
    return subject, ""


_ARTIFACT = (rf"(?:(?:the|an?|this)\s+)?(?:(?:accompanying|underlying|supplementary)\s+)?"
    rf"(?:data\s*set|appendix|annex|supplement|(?:earlier|previous)\s+{_DOCUMENT})\b"
    r"(?:\s+on\s+[\w-]+(?:\s+[\w-]+){0,3}?)?")
_ARTIFACTS = rf"(?P<subjects>{_ARTIFACT}(?:\s+and\s+{_ARTIFACT})*)"
_SOURCE_DATE_PRECISION = r"(?:exact|precise|specific)"
_SOURCE_DATE_FIELD = (
    rf"(?:{_SOURCE_DATE_PRECISION}\s+)?(?P<field>{_DATE_FIELD_WORDS}|date|timing)\b"
    r"(?:\s+(?:for|of)\s+(?P<owner>[^,;.!?()]+?))?")
_SOURCE_DATE_REFERENCE = (
    rf"\b(?:(?P<possessor>{_ARTIFACT})['’]s\s+|(?P<determiner>the|this|that|its|their|any|a|an)\s+)?"
    + _SOURCE_DATE_FIELD)
_CONFIRMATION_HAVE = r"(?:has|have|had)"
_CONFIRMATION_BE = r"(?:am|is|are|was|were)"
_CONFIRMATION_ADVERBS = r"(?:(?:yet|still|ever|already|now|[a-z][\w-]*ly)\s+)*"
_CONFIRMATION_LIMITERS = r"(?:only|just|merely|simply|solely)"
_CONFIRMATION_ADDITIVE = rf"\bnot\s+{_CONFIRMATION_LIMITERS}\b"
_CONFIRMATION_NEGATION = rf"(?:\s+{_CONFIRMATION_ADVERBS}(?!{_CONFIRMATION_ADDITIVE})(?:not|never)\b|n['’]t\b)"
_CONFIRMATION_MODAL_NEGATION = rf"(?:cannot|can['’]t|(?:can|could){_CONFIRMATION_NEGATION})"
_CONFIRMATION_NEGATED_ACTION = rf"(?:{_CONFIRMATION_MODAL_NEGATION}|(?:{_CONFIRMATION_HAVE}|do|does|did){_CONFIRMATION_NEGATION})"
_CONFIRMATION_PENDING_OR_UNABLE = (
    rf"(?:{_CONFIRMATION_HAVE}\s+{_CONFIRMATION_ADVERBS}yet\s+to"
    rf"|(?:{_CONFIRMATION_BE}|{_CONFIRMATION_HAVE}\s+{_CONFIRMATION_ADVERBS}been)"
    rf"\s+{_CONFIRMATION_ADVERBS}(?:{_CONFIRMATION_ADDITIVE}\s+)?unable\s+to"
    rf"|{_CONFIRMATION_BE}{_CONFIRMATION_NEGATION}\s+{_CONFIRMATION_ADVERBS}able\s+to"
    rf"|{_CONFIRMATION_NEGATED_ACTION}\s+{_CONFIRMATION_ADVERBS}(?:be|been)\s+{_CONFIRMATION_ADVERBS}able\s+to)")
# A date can be described through an action, a passive participle, or a confirmation noun.
_SOURCE_CONFIRMATION_FORMS = (
    ("confirm", "confirmed", "confirmation"),
    ("verify", "verified", "verification"),
    ("validate", "validated", "validation"),
    ("corroborate", "corroborated", "corroboration"),
    ("substantiate", "substantiated", "substantiation"),
    ("determine", "determined", "determination"),
    ("establish", "established", "establishment"),
    ("finalize", "finalized", "finalization"),
    ("finalise", "finalised", "finalisation"),
    ("settle", "settled", "settlement"),
    ("resolve", "resolved", "resolution"),
)
_CONFIRMATION_ACTION = "(?:" + "|".join(
    form for base, completed, _ in _SOURCE_CONFIRMATION_FORMS for form in (base, completed)
) + ")"
_CONFIRMATION_PARTICIPLE = "(?:" + "|".join(completed for _, completed, _ in _SOURCE_CONFIRMATION_FORMS) + ")"
_SOURCE_CONFIRMATION_NOUN = "(?:" + "|".join(noun for _, _, noun in _SOURCE_CONFIRMATION_FORMS) + ")"
_CONFIRMATION_PARTICIPLE_RE = re.compile(rf"\b{_CONFIRMATION_PARTICIPLE}\b", re.I)
# In a passive clause, modifiers follow the auxiliaries. A limiter after "been" can still be additive.
_CONFIRMATION_PASSIVE_ADVERBS = rf"(?!{_CONFIRMATION_ADVERBS}{_CONFIRMATION_LIMITERS}\b){_CONFIRMATION_ADVERBS}"
_SOURCE_NEGATED_PASSIVE = (
    rf"(?:(?:{_CONFIRMATION_PENDING_OR_UNABLE}|{_CONFIRMATION_MODAL_NEGATION})"
    rf"\s+{_CONFIRMATION_PASSIVE_ADVERBS}(?:be|have\s+{_CONFIRMATION_PASSIVE_ADVERBS}been)"
    rf"|{_CONFIRMATION_HAVE}{_CONFIRMATION_NEGATION}\s+{_CONFIRMATION_PASSIVE_ADVERBS}been"
    rf"|{_CONFIRMATION_BE}{_CONFIRMATION_NEGATION})\s+{_CONFIRMATION_PASSIVE_ADVERBS}")
_SOURCE_PASSIVE_CONFIRMATION = rf"{_SOURCE_NEGATED_PASSIVE}{_CONFIRMATION_PARTICIPLE}"
_SOURCE_CONFIRMATION_MODIFIERS = r"(?:(?:[a-z][\w-]*(?:al|ent|ary|ive|ic)|further|third[- ]party)\s+)*"
_SOURCE_PENDING_VERIFICATION = (
    r"(?:subject\s+to|awaits?|awaiting|needs?|requires?)\s+"
    rf"(?:(?:an?|the)\s+)?{_SOURCE_CONFIRMATION_MODIFIERS}(?:{_SOURCE_CONFIRMATION_NOUN}|change|revision)")
_SOURCE_UNRESOLVED_DATE = r"(?:unknown|undetermined|unresolved|unsettled|unavailable|unverified|unconfirmed|uncertain|unclear)"
_SOURCE_DATE_STATUS = re.compile(
    rf"(?:\b{_SOURCE_CONFIRMATION_NOUN}\s+(?:of|for)\s+)?" +
    _SOURCE_DATE_REFERENCE +
    rf"(?:(?:['’]s)?\s+{_SOURCE_CONFIRMATION_NOUN})?"
    rf"\s+(?:{_SOURCE_PASSIVE_CONFIRMATION}"
    rf"|(?:(?:is|was|remain(?:s|ed)?|(?:has|had)(?: been)?)\s+)?{_CONFIRMATION_ADVERBS}"
    rf"(?:(?:as\s+yet\s+)?{_SOURCE_UNRESOLVED_DATE}|provisional|preliminary|tentative|approximate|pending|outstanding|"
    rf"(?!{_CONFIRMATION_ADDITIVE})not\s+{_CONFIRMATION_PASSIVE_ADVERBS}(?:been\s+)?"
    rf"{_CONFIRMATION_PASSIVE_ADVERBS}(?:{_CONFIRMATION_PARTICIPLE}|known|available|final)|"
    rf"(?:yet\s+)?to be\s+{_CONFIRMATION_ADVERBS}{_CONFIRMATION_PARTICIPLE}|"
    rf"{_SOURCE_PENDING_VERIFICATION}|(?:may|could)\s+change))\b", re.I)
# A following time phrase can qualify the act of confirmation without becoming part of the date object.
_SOURCE_CONFIRMATION_END = (
    r"(?=\s*(?:[,;.!?)]|$)|\s+(?:and|or|but|although|while|before|after)\b"
    r"|\s+(?:as (?:of|at)|up to|at (?:the|that|this) time (?:of|that))\s+\w"
    rf"|\s+on\s+{_LITERAL}\b|\s+(?:at|by|in|since|until|through)\s+(?:{_LITERAL}"
    r"|(?:that|this|last|next)\s+(?:day|week|month|year)|press time|publication)\b)")
_SOURCE_DATE_CONFIRMATION = re.compile(
    rf"\b(?:{_CONFIRMATION_PENDING_OR_UNABLE}|{_CONFIRMATION_NEGATED_ACTION})\s+{_CONFIRMATION_ADVERBS}"
    rf"{_CONFIRMATION_ACTION}\s+" +
    _SOURCE_DATE_REFERENCE + r"(?:\s+yet)?" + _SOURCE_CONFIRMATION_END, re.I)
_FACTUAL_AFFIRMATIVE_PASSIVE = (
    rf"(?:{_CONFIRMATION_BE}|{_CONFIRMATION_HAVE}\s+{_CONFIRMATION_ADVERBS}been)\s+{_CONFIRMATION_ADVERBS}")
_SOURCE_AFFIRMATIVE_PASSIVE = (
    rf"(?:{_FACTUAL_AFFIRMATIVE_PASSIVE}|(?:can|could)\s+{_CONFIRMATION_ADVERBS}be\s+{_CONFIRMATION_ADVERBS})")
_SOURCE_CONFIRMED_FOR = rf"(?:\s+for\s+(?P<confirmed_for>[^,;.!?()]+?){_SOURCE_CONFIRMATION_END})?"
_SOURCE_DATE_CERTAINTY = rf"(?:{_CONFIRMATION_PARTICIPLE}|known|firm|definite|fixed|final|certain|reliable)"
_SOURCE_DATE_CERTAINTY_STATE = rf"(?:{_SOURCE_DATE_CERTAINTY}|available)\b"
_DATE_CONFIRMATION = re.compile(
    rf"{_ARTICLE_DATE_LABEL}\s+{_FACTUAL_AFFIRMATIVE_PASSIVE}{_SOURCE_DATE_CERTAINTY_STATE}"
    r"|(?:出版|发布|發布|发表|發表|更新|修订|修訂)日期\s*(?:已确认|已確認|已核实|已核實)", re.I)
_DATE_ABSENCE = re.compile(
    rf"\b(?:no|without)\s+(?:{_SOURCE_DATE_CERTAINTY}\s+|confirmation of\s+(?:the\s+)?)?{_ARTICLE_DATE_LABEL}"
    rf"|{_ARTICLE_DATE_LABEL}\s+(?:{_SOURCE_NEGATED_PASSIVE}{_SOURCE_DATE_CERTAINTY_STATE}"
    rf"|(?:(?:{_CONFIRMATION_BE}|remains?|remained|{_CONFIRMATION_HAVE}\s+been)\s+)?"
    rf"{_CONFIRMATION_ADVERBS}{_SOURCE_UNRESOLVED_DATE}\b)"
    rf"|\b{_CONFIRMATION_NEGATED_ACTION}\s+{_CONFIRMATION_ADVERBS}{_CONFIRMATION_ACTION}\s+"
    rf"(?:(?:the|its|an?|any)\s+)?{_ARTICLE_DATE_LABEL}"
    r"|(?:没有|沒有|尚无|尚無|无|無)(?:已确认的|已確認的)?(?:出版|发布|發布|发表|發表|更新|修订|修訂)日期"
    r"|(?:出版|发布|發布|发表|發表|更新|修订|修訂)日期\s*(?:尚未确认|尚未確認|未确认|未確認|未知)", re.I)
_SOURCE_ABSENT_DATE_PREFIX = rf"\b(?P<determiner>no)\s+(?:{_SOURCE_DATE_PRECISION}\s+)?"
_SOURCE_DATE_CERTAINTY_MODIFIER = rf"{_CONFIRMATION_ADVERBS}{_SOURCE_DATE_CERTAINTY}\s+"
# The date or its confirmation can be absent even when the associated verb is affirmative.
_SOURCE_ABSENT_DATE = re.compile(
    _SOURCE_ABSENT_DATE_PREFIX + rf"(?:{_SOURCE_DATE_CERTAINTY_MODIFIER})?{_SOURCE_DATE_FIELD}"
    rf"\s+{_SOURCE_AFFIRMATIVE_PASSIVE}{_SOURCE_DATE_CERTAINTY_STATE}"
    + _SOURCE_CONFIRMED_FOR, re.I)
_SOURCE_ABSENT_QUALIFIED_DATE = re.compile(
    _SOURCE_ABSENT_DATE_PREFIX + _SOURCE_DATE_CERTAINTY_MODIFIER + _SOURCE_DATE_FIELD
    + rf"(?:\s+{_CONFIRMATION_ADVERBS}{_SOURCE_DATE_CERTAINTY_STATE}{_SOURCE_CONFIRMED_FOR}"
    rf"|{_SOURCE_CONFIRMATION_END})", re.I)
_SOURCE_CONFIRMATION_PRESENCE = (
    rf"(?:exists?|existed|{_SOURCE_AFFIRMATIVE_PASSIVE}(?:available|provided|issued|received|recorded))\b")
_SOURCE_ABSENT_CONFIRMATION = re.compile(
    rf"\b(?:no|without(?:\s+(?:any|an?))?)\s+{_SOURCE_CONFIRMATION_MODIFIERS}{_SOURCE_CONFIRMATION_NOUN}"
    rf"(?:\s+{_SOURCE_CONFIRMATION_PRESENCE})?\s+(?:of|for)\s+{_SOURCE_DATE_REFERENCE}"
    rf"(?:\s+{_SOURCE_CONFIRMATION_PRESENCE})?" + _SOURCE_CONFIRMED_FOR + _SOURCE_CONFIRMATION_END, re.I)
_ARTIFACT_PUBLICATION = (rf"(?:(?:was|were|{_PERFECT_AUXILIARY})\s+(?:both\s+)?(?:published|released|issued|made public)"
    r"|became\s+(?:publicly available|public))")
_CURRENT_RELATIVE = re.compile(
    rf"\b{_CURRENT_DOCUMENT}{_RELATIVE_CLAUSE}{_ARTIFACT_PUBLICATION}\b{_DATE_CONNECTOR}{_DATE_VALUE}", re.I)
_ARTIFACT_RELATIVE = re.compile(
    rf"\b(?=(?:the|an?|this|accompanying|underlying|supplementary|earlier|previous)\s)"
    rf"{_ARTIFACTS}{_RELATIVE_CLAUSE}(?P<predicate>{_ARTIFACT_PUBLICATION})\b{_DATE_CONNECTOR}{_DATE_VALUE}", re.I)
_ARTIFACT_DATES = (
    re.compile(rf"^\s*{_ARTIFACTS}\s+(?:both\s+)?{_ARTIFACT_PUBLICATION}{_DATE_CONNECTOR}{_DATE_VALUE}", re.I),
    re.compile(rf"{_ENGLISH_PUBLICATION}\s+{_ARTIFACTS}{_DATE_CONNECTOR}{_DATE_VALUE}", re.I),
    _ARTIFACT_RELATIVE,
    re.compile(rf"^\s*(?:on|in)\s+{_DATE_VALUE}\s*,\s*{_ARTIFACTS}\s+{_ARTIFACT_PUBLICATION}", re.I),
)


def _artifact_subjects(match):
    subjects = set()
    for item in re.split(r"\s+and\s+", match["subjects"], flags=re.I):
        if label := _RELATED_SUBJECT.match(item) or _OTHER_DOCUMENT.match(item):
            qualifier = " ".join(item[label.end():].casefold().split())
            subjects.add((_other_subject(item), qualifier))
    return subjects


def _publication_field(before, after):
    after = after.rstrip(" \t.!?;。！？；")
    field = _FIELD_DATE_SUFFIX.fullmatch(after) or _CHINESE_FIELD_SUFFIX.fullmatch(after)
    if field:
        return field, field.groupdict().get("lead") or ""
    field = _FIELD_DATE_PREFIX.search(before) or _CHINESE_FIELD_PREFIX.fullmatch(before)
    return (field, before[:field.start()]) if field else (None, "")


def _appearance_subject(prefix, suffix, titles=()):
    from .wiki_agent import _strip_markdown

    predicate = _APPEARANCE_BEFORE_DATE.search(prefix)
    negative = False
    if predicate:
        subject = prefix[:predicate.start()]
    elif prefix.strip().casefold() in {"", "on", "in"} and (
            predicate := _APPEARANCE_AFTER_DATE.match(suffix.rstrip(" \t.!?;。！？；"))):
        subject = predicate["subject"]
        negative = bool(predicate["negative"])
    else:
        return "", False
    subject = _strip_markdown(subject).strip(" \"'“”‘’«»《》").casefold()
    if "," in subject and subject not in titles:
        local_subject = subject.rsplit(",", 1)[-1].strip(" \"'“”‘’«»《》")
        if local_subject in titles or _SPOKEN_ARTICLE_SUBJECT.fullmatch(local_subject):
            subject = local_subject
    return subject, negative


def _field_reference(field, lead, titles):
    from .wiki_agent import _strip_markdown

    owner = field["owner"]
    if not owner:
        lead = _strip_markdown(lead)
        if re.search(r"\bits$", lead, re.I):
            return "pronoun", None
        possessive = re.search(r"['’]s$", lead, re.I)
        if not possessive:
            other = _other_reference(lead)
            return ("other", other) if other else ("current", None)
        owner = lead[:possessive.start()]
    owner = _strip_markdown(owner)
    title = owner.strip(" \"“”‘’«»'《》").casefold()
    unlabelled = re.sub(rf"^{_CURRENT_DOCUMENT}\s+", "", owner, flags=re.I).strip(" \"“”‘’«»'").casefold()
    for name in (title, unlabelled):
        if name in titles:
            return "current", name
    if re.fullmatch(rf"{_CURRENT_DOCUMENT}|{_CHINESE_CURRENT_DOCUMENT}", owner, re.I):
        return "current", None
    other = ("dataset", "") if owner in {"数据集", "配套数据集"} else _other_reference(owner)
    return ("other", other) if other else ("unknown", None)


def _source_question_proposition(question):
    for link in _SOURCE_QUESTION_TIME_LINK.finditer(question):
        proposition = question[:link.start()]
        context = question[link.end():]
        if not _SEPARATE_EVIDENCE_QUESTION.fullmatch(proposition) or _QUESTION_COORDINATION.search(context):
            continue
        if (_SOURCE_QUESTION_TIME_NOUN.fullmatch(context)
                or link["connector"].casefold() in {"before", "after", "since", "until", "when", "while"}
                and _SOURCE_QUESTION_TIME_CLAUSE.fullmatch(context)):
            return proposition
    return question


def _source_question_propositions(question):
    # A coordinated predicate can repeat its subject, borrow it, or introduce a new question.
    proposition, *continuations = _QUESTION_SPLIT.split(question)
    for conjunction, clause in zip(continuations[::2], continuations[1::2]):
        if re.match(r"whether\b", clause, re.I):
            next_proposition = f" {clause}"
        else:
            next_proposition = f" whether {clause}"
            if not _SEPARATE_EVIDENCE_QUESTION.fullmatch(next_proposition):
                current = _SEPARATE_EVIDENCE_QUESTION.fullmatch(proposition)
                subject = (current["active_subject"] or current["passive_subject"]) if current else None
                next_proposition = f" whether {subject} {clause}" if subject else ""
                if not _SEPARATE_EVIDENCE_QUESTION.fullmatch(next_proposition):
                    proposition += conjunction + clause
                    continue
        yield _source_question_proposition(proposition)
        proposition = next_proposition
    yield _source_question_proposition(proposition)


def _source_date_uncertain(suffix, subject, qualifier):
    if uncertainty := _UNCERTAIN_SUFFIX.match(suffix):
        aside = _TRAILING_DATE_ASIDE.match(suffix)
        if not aside or (not aside["parenthetical"] and aside.end() != len(suffix)):
            return True
        question = suffix[uncertainty.end():aside.end()].rstrip(" \t.!?;。！？；)）")
        if not all(
            _SEPARATE_EVIDENCE_QUESTION.fullmatch(proposition)
            and not _SOURCE_DATE_QUESTION.search(proposition) and not _VISIBLE_DATE.search(proposition)
            for proposition in _source_question_propositions(question)
        ):
            return True
        suffix = suffix[aside.end():]
    # The original date assertion can still be qualified after an unrelated parenthetical.
    statuses = chain(
        _SOURCE_DATE_STATUS.finditer(suffix),
        _SOURCE_DATE_CONFIRMATION.finditer(suffix),
        _SOURCE_ABSENT_DATE.finditer(suffix),
        _SOURCE_ABSENT_QUALIFIED_DATE.finditer(suffix),
        _SOURCE_ABSENT_CONFIRMATION.finditer(suffix),
    )
    for status in statuses:
        groups = status.groupdict()
        owner_text = groups.get("possessor") or groups["owner"] or groups.get("confirmed_for") or ""
        owner = _other_reference(owner_text)
        if status["field"].casefold() in {"date", "timing"}:
            # A bare date must refer back to the assertion or name its document, rather than an event.
            if not (status["determiner"] or owner):
                continue
            if owner_text and not (owner or re.fullmatch(_CURRENT_DOCUMENT, owner_text, re.I)):
                continue
        if owner in {None, (subject, ""), (subject, qualifier)}:
            return True
    return False


def _approved_other_date(subject, value, sources, numbers, qualifier):
    proved = set()
    for number in numbers:
        source = sources.get(number)
        if source is None or not all(source.identity):
            continue
        for sentence in _source_sentences(source.summary):
            dates = _visible_dates(sentence)
            for clause, start, left, right, match in _local_date_candidates(sentence, sentence, _ARTIFACT_DATES, dates, (), ()):
                prefix = clause[:match.start()]
                # A subject join can split the date clause in the middle of its source aside.
                if _uncertain_date_prefix(prefix) or _source_date_uncertain(sentence[start + match.end():], subject, qualifier):
                    continue
                if match.re in _ARTIFACT_DATES:
                    matched = (subject, qualifier) in _artifact_subjects(match)
                else:
                    first, last = _statement_bounds(clause, left, right)
                    before = clause[first:left]
                    field, lead = _publication_field(before, clause[right:last])
                    if field:
                        matched = (not field.groupdict().get("negative")
                            and _field_reference(field, lead, ()) == ("other", (subject, qualifier)))
                    else:
                        spoken_subject, negated = _appearance_subject(before, clause[right:last])
                        matched = bool(not negated and spoken_subject
                            and _other_reference(spoken_subject) == (subject, qualifier))
                if matched:
                    proved.add((source.identity, _calendar_literal(match["literal"])))
    return len(proved) == 1 and publication_claim_is_supported(value, next(iter(proved))[1])


def _other_date_role(subject, value, sources, numbers, qualifier="", *, require_proof=False):
    # A month's approved date belongs to its own record. The summary is not a date record for another object.
    if require_proof or any(_month_source(sources.get(number)) for number in numbers):
        return "unknown"
    if _approved_other_date(subject, value, sources, numbers, qualifier):
        return "other"
    requires_source_topic = subject.startswith(("earlier ", "previous ")) or subject in {"dataset", "appendix", "annex", "supplement"}
    return "unknown" if requires_source_topic else "other"


def _subject_in_context(before, titles):
    from .wiki_agent import _strip_markdown

    antecedent = CLAUSE_BOUNDARY.split(_strip_markdown(before).strip(" \t.!?;。！？；:—-\"“”«»"))[-1].lstrip()
    if not re.search(r"\w", antecedent) or re.fullmatch(r"(?:on|in)", antecedent, re.I):
        return "", ""
    if other := _other_reference(antecedent):
        subject = _RELATED_SUBJECT.match(antecedent) or _OTHER_DOCUMENT.match(antecedent)
        remainder = antecedent[subject.end():]
        if re.search(rf"\b{_CURRENT_DOCUMENT}\b", remainder, re.I) or _RELATED_MATERIAL.search(remainder) or _OTHER_DOCUMENT.search(remainder):
            return "unknown", ""
        return "other", other
    generic = re.match(rf"{_CURRENT_DOCUMENT}\b", antecedent, re.I)
    named = next((title for title in titles if antecedent.casefold().startswith(title + " ")), "")
    if not generic and not named:
        return "unknown", ""
    remainder = antecedent[generic.end():] if generic else antecedent[len(named):]
    if _RELATED_MATERIAL.search(remainder) or _OTHER_DOCUMENT.search(remainder):
        return "unknown", ""
    return "current", ""


def _source_numbers(numbers, sources, title=None):
    selected = tuple(number for number in numbers if number in sources
        and (title is None or sources[number].title.casefold() == title))
    identities = {sources[number].identity for number in selected}
    return selected if len(identities) == 1 and all(next(iter(identities))) else ()


def _appearance_month_binding(subject, bound, sources, monthly, asked_titles):
    """Keep a conversational date bound only when its subject and actual source agree."""
    if not subject or len(bound) != 1 or bound[0] not in monthly:
        return ()
    title = sources[bound[0]].title.casefold()
    if (title and title == subject or re.fullmatch(_CURRENT_DOCUMENT, subject)
            and (not asked_titles or asked_titles == {title})):
        return bound
    return ()


def _previous_context(answer, start, numbers, sources):
    from .wiki_agent import _strip_markdown

    previous = answer[:start].rstrip().rsplit("\n", 1)[-1]
    previous = previous[_list_body_offset(previous):]
    trailing = next((match for match in ANSWER_CITATIONS.finditer(previous) if match.end() == len(previous)), None)
    if trailing is None:
        return _strip_markdown(previous), False
    previous_indices = re.findall(r"\d+", trailing[0])
    previous_sources = {sources[number].identity for number in previous_indices if number in sources}
    current_sources = {sources[number].identity for number in numbers if number in sources}
    all_references_known = all(number in sources for number in (*numbers, *previous_indices))
    same_source = all_references_known and current_sources == previous_sources and len(current_sources) == 1
    return _strip_markdown(previous[:trailing.start()]), same_source


def _pronoun_role(answer, first, context, sources, numbers, question):
    titles = [sources[number].title.casefold() for number in numbers if number in sources and sources[number].title]
    role, other = _subject_in_context(context, titles)
    if role:
        return role, other
    previous, shared_source = _previous_context(answer, first, numbers, sources)
    scoped_question = any(title in question for title in titles)
    if not previous or _PUBLICATION_HEADING.fullmatch(previous):
        return ("current" if scoped_question else "unknown"), ""
    if not shared_source:
        return "unknown", ""
    if any(previous == sources[number].summary for number in numbers if number in sources):
        return ("current" if scoped_question else "unknown"), ""
    role, other = _subject_in_context(previous, titles)
    if role in {"current", "other"}:
        return role, other
    return "unknown", ""


def _visible_dates(fragment):
    return tuple(match for match in _VISIBLE_DATE.finditer(fragment) if re.search(r"\d", match["literal"]))


def _inside(position, spans):
    return any(span.start() <= position < span.end() for span in spans)


def _sentence_breaks(fragment, protected):
    return tuple(boundary for boundary in CLAUSE_BOUNDARY.finditer(fragment)
        if not _inside(boundary.start(), protected))


def _source_sentences(summary):
    start = 0
    for boundary in _sentence_breaks(summary, _visible_dates(summary)):
        yield summary[start:boundary.start()]
        start = boundary.end()
    yield summary[start:]


def _month_source(source):
    return source and all(source.identity) and len(source.date or "") == 7


def _quoted_summary_excerpt(text, sources, numbers):
    if not numbers:
        return False
    from .wiki_agent import _strip_markdown

    punctuation = " .!?;。！？；"
    excerpt = tuple(sentence.strip(punctuation) for sentence in _source_sentences(_strip_markdown(text)))
    complete = any(_month_source(source) for source in sources.values())
    for number in numbers:
        source = sources.get(number)
        if not source or not all(source.identity) or not source.summary:
            continue
        approved = tuple(sentence.strip(punctuation) for sentence in _source_sentences(source.summary))
        # For a month-only record, a missing source sentence may qualify or correct the one quoted.
        if excerpt == approved or not complete and any(
            excerpt == approved[start:start + len(excerpt)] for start in range(len(approved))
        ):
            return True
    return False


def _article_date_assertions(sentence):
    if stable := _ARTICLE_STABILITY_DATE.fullmatch(sentence):
        relation = "since_revision" if stable["latest"] else "since_date"
        role = _ARTICLE_VERSION_STATUS.match(sentence, stable.start("revision_date"))
        yield role, _calendar_literal(stable["literal"]), relation, False
        return
    dates = _visible_dates(sentence)
    prior_end = 0
    previous_roles = ()
    for index, date in enumerate(dates):
        roles = tuple(_ARTICLE_DATE_ROLE.finditer(sentence, prior_end, date.start()))
        if not roles:
            next_start = dates[index + 1].start() if index + 1 < len(dates) else len(sentence)
            roles = tuple(_ARTICLE_DATE_ROLE.finditer(sentence, date.end(), next_start))
        contrast = _ARTICLE_DATE_CONTRAST.fullmatch(sentence, prior_end, date.start())
        inherited_roles = not roles and contrast
        if inherited_roles:
            roles = previous_roles
        if roles:
            negated = any(_DATE_NEGATED_PREDICATE.search(sentence[prior_end:anchor])
                for anchor in (date.start(), *(role.start() for role in roles)))
            negated = negated or bool(contrast and contrast["negative"])
            for role in roles:
                link = sentence[role.end():date.start()] if role.end() <= date.start() else sentence[date.end():role.start()]
                relationship = _ARTICLE_DATE_LINK.fullmatch(_ARTICLE_DATE_LINK_ASIDE.sub(" ", link))
                relation = (relationship.lastgroup or "equal") if relationship else "unproved"
                if inherited_roles:
                    relation = "equal"
                elif not _ARTICLE_CLAIM_PRELUDE.fullmatch(sentence[prior_end:min(role.start(), date.start())]):
                    relation = "unproved"
                if index == len(dates) - 1 and not _ARTICLE_CLAIM_TAIL.fullmatch(sentence[max(role.end(), date.end()):]):
                    relation = "unproved"
                yield role, _calendar_literal(date["literal"]), relation, negated
        previous_roles = roles
        prior_end = date.end()
    for pattern, negated in ((_DATE_CONFIRMATION, False), (_DATE_ABSENCE, True)):
        for availability in pattern.finditer(sentence):
            if (not _ARTICLE_CLAIM_PRELUDE.fullmatch(sentence[:availability.start()])
                    or not _ARTICLE_CLAIM_TAIL.fullmatch(sentence[availability.end():])):
                continue
            for role in _ARTICLE_DATE_ROLE.finditer(sentence, availability.start(), availability.end()):
                yield role, None, "confirmation", negated
    if not dates:
        for role in _ARTICLE_OCCURRENCE_ROLE.finditer(sentence):
            prefix = sentence[:role.start()]
            if not _ARTICLE_CLAIM_PRELUDE.fullmatch(prefix) or not _ARTICLE_CLAIM_TAIL.fullmatch(sentence[role.end():]):
                continue
            negated = bool(_DATE_NEGATED_PREDICATE.search(prefix))
            if negated or _ARTICLE_OCCURRENCE_AUXILIARY.search(prefix):
                yield role, None, "occurrence", negated


def _article_date_role_positions(fragment):
    if stable := _ARTICLE_STABILITY_DATE.fullmatch(fragment):
        return {stable.start("revision_date")}
    positions = {status.start() for status in _ARTICLE_VERSION_STATUS.finditer(fragment)}
    for role in _ARTICLE_DATE_ROLE.finditer(fragment):
        prefix = fragment[:role.start()]
        if _ARTICLE_RESEARCH_CHANGE.match(fragment, role.start()):
            continue
        if role[0].casefold() == "update" and re.search(r"\ban\s+$", prefix, re.I) and not _visible_dates(fragment):
            topic = _TOPIC_UPDATE.match(fragment, role.end())
            if topic and not _ARTICLE_DATE_LOOKUP.search(fragment[topic.end():]):
                continue
        if (role[0].casefold() == "publication" and _DOCUMENT_DETERMINER.search(prefix)
                and _PUBLICATION_ARTIFACT.match(fragment, role.end())):
            continue
        if (_ARTICLE_OCCURRENCE_ROLE.fullmatch(role[0])
                and not _ARTICLE_OCCURRENCE_AUXILIARY.search(prefix)
                and _ARTICLE_OTHER_OBJECT.match(fragment, role.end())):
            continue
        positions.add(role.start())
    return positions


def _article_subject_clauses(sentence, title_pattern):
    """Separate explicitly named subjects without borrowing another sentence's citations."""
    protected = [*_ARTICLE_PROOF_ASIDE.finditer(sentence), *_visible_dates(sentence)]
    if title_pattern:
        protected.extend(title_pattern.finditer(sentence))
    start = 0
    for join in _ARTICLE_CLAIM_JOIN.finditer(sentence):
        if _inside(join.start(), protected):
            continue
        following = sentence[join.end():].lstrip(' \t"“‘«《')
        if (_ARTICLE_EXPLICIT_SUBJECT.match(following) or _other_reference(following)
                or title_pattern and title_pattern.match(following)):
            yield sentence[start:join.start()]
            start = join.end()
    yield sentence[start:]


def _article_claim_fragments(fragment):
    subordinate = []

    def separate(aside):
        if not _article_date_role_positions(aside[0]):
            return " "
        if not _ARTICLE_ASIDE_OWNER.search(fragment[:aside.start()]):
            return aside[0]
        text = aside[0].strip(" \t,，()（）–—")
        # These forms share the adjacent article as their subject, including a reduced relative.
        if relative := re.match(r"which\s+", text, re.I):
            subordinate.append("The report " + text[relative.end():])
        elif _ARTICLE_REDUCED_PREDICATE.match(text):
            subordinate.append("The report was " + text)
        elif _ARTICLE_CHINESE_PREDICATE.match(text):
            subordinate.append("该报告" + text)
        else:
            return aside[0]
        return " "

    return (_ARTICLE_PROOF_ASIDE.sub(separate, fragment), *subordinate)


def _only_other_subject_date_claims(clause):
    """Exempt only claims that still belong to the explicitly named supporting item."""
    clause = clause.lstrip()
    subject = _RELATED_SUBJECT.match(clause) or _OTHER_DOCUMENT.match(clause)
    if not subject:
        return False

    # Use the same whole-claim grammar. Changing just the leading subject for this
    # check must leave every dated predicate provably attached to that subject.
    claim = "The report" + clause[subject.end():]
    # A closed range is one predicate about this subject, not a second date claim.
    claim = _OTHER_SUBJECT_DATE_RANGE.sub(lambda match: "on " + (match["between"] or match["from"]), claim)
    positions = _article_date_role_positions(claim)
    if not positions:
        return True
    proved = {role.start() for role, _, relation, _ in _article_date_assertions(claim)
        if relation != "unproved"}
    return positions <= proved


def _article_date_bounds(value):
    if not re.fullmatch(r"\d{4}-\d{2}(?:-\d{2})?", value):
        return None
    try:
        start = date.fromisoformat(value if len(value) == 10 else value + "-01")
    except ValueError:
        return None
    end = start if len(value) == 10 else start.replace(day=monthrange(start.year, start.month)[1])
    return start, end


def _article_date_assertion_matches(expected, value, relation, negated, *, updated=None):
    if relation == "confirmation":
        return bool(expected) != negated
    if relation == "occurrence":
        # A verified date proves the event occurred. A missing field cannot prove it did not.
        return bool(expected) and not negated
    if not expected or not value:
        return False
    if relation == "equal":
        if not negated:
            return expected == value
        return value[:4].isdigit() and not (
            publication_claim_is_supported(value, expected) or publication_claim_is_supported(expected, value))
    approved, compared = _article_date_bounds(expected), _article_date_bounds(value)
    if not approved or not compared:
        return False
    if relation in {"since_date", "since_revision"}:
        last_update = _article_date_bounds(updated) if updated else None
        if updated and (not last_update or last_update[1] > compared[0]):
            return False
        return expected == value if relation == "since_revision" else approved[1] <= compared[0]
    if relation == "before":
        return approved[0] >= compared[0] if negated else approved[1] < compared[0]
    if relation == "after":
        return approved[1] <= compared[1] if negated else approved[0] > compared[1]
    return False


def article_date_answer_gaps(answer, sources, question):
    """Return approved article numbers whose visible dates or requested date roles need verified evidence."""
    from .wiki_agent import _strip_markdown

    fields = {number: {kind: value for kind, value in (("publication_date", source.date), *source.change_dates) if value}
        for number, source in sources.items() if all(source.identity) and not source.event_fields}
    if not fields:
        return set()
    titles = {number: _strip_markdown(sources[number].title).casefold() for number in fields}
    title_pattern = re.compile(_title_expression({title for title in titles.values() if title}), re.I) if any(titles.values()) else None
    quoted, unsafe = set(), set()
    if any(_ARTICLE_DATE_KEYS.search(body) for body in _FENCED_EVIDENCE.split(answer)[1::2]):
        unsafe.update(fields)
    verified = {number: set() for number in fields}
    for start, end, references, _ in _reference_spans(answer):
        raw = answer[start:end]
        cited = fields.keys() & set(references)
        if _quoted_summary_excerpt(raw, sources, references):
            quoted.update(cited)
            continue
        if any(raw.strip() + f" [{number}]" == approved_change_note_block(number, sources[number])
                for number in cited):
            continue
        visible = _visible_fragment(raw[_list_body_offset(raw):])
        for sentence in _source_sentences(visible):
            if _quoted_summary_excerpt(sentence, sources, references):
                quoted.update(cited)
                continue
            for clause in _article_subject_clauses(sentence, title_pattern):
                named = {number for number, title in titles.items() if title and title in clause.casefold()}
                if not named and _only_other_subject_date_claims(clause):
                    continue
                candidates = named or cited
                if not candidates and (not references or not set(references) & sources.keys()):
                    candidates = fields.keys()
                if not candidates:
                    continue
                visible_claim = title_pattern.sub("the report", clause) if title_pattern else clause
                bound = set(candidates) & cited
                one_source = len({sources[number].identity for number in candidates}) == 1
                for fragment in _article_claim_fragments(visible_claim):
                    role_positions = _article_date_role_positions(fragment)
                    unproved = role_positions.copy()
                    for role, value, relation, negated in _article_date_assertions(fragment):
                        if role.start() not in role_positions:
                            continue
                        unproved.discard(role.start())
                        if not one_source or not bound or not all(
                                _article_date_assertion_matches(fields[number].get(role.lastgroup), value, relation,
                                    negated, updated=fields[number].get("updated_date"))
                                for number in bound):
                            unsafe.update(candidates)
                        # An affirmative date or a proved absence answers the field request.
                        elif (relation == "equal" and not negated) or (relation == "confirmation" and negated):
                            for number in bound:
                                verified[number].add(role.lastgroup)
                    if unproved:
                        unsafe.update(candidates)

    visible_question = _strip_markdown(question)
    mentions = {number for number, title in titles.items() if title and title in visible_question.casefold()}
    question_without_titles = title_pattern.sub("", visible_question) if title_pattern else visible_question
    date_request = re.sub(rf"\b(?:updated|revised)\s+(?={_DOCUMENT}\b)", "", question_without_titles, flags=re.I)
    roles_requested = {match.lastgroup for match in _ARTICLE_DATE_ROLE.finditer(date_request)}
    if requests_article_dates(question_without_titles):
        blocks = {block.strip() for block in answer.split("\n\n")}
        for number in mentions or fields.keys():
            source = sources[number]
            required_roles = roles_requested or fields[number].keys()
            if (not required_roles or not required_roles <= verified[number]
                    or source.summary and number not in quoted
                    or source.change_note and approved_change_note_block(number, source) not in blocks):
                unsafe.add(number)
    return unsafe


_MARKDOWN_HEADING = re.compile(r"(#{1,4})[ \t]+(.+)")


def _markdown_headings(answer):
    """Yield heading levels and offsets for the headings rendered by chat."""
    in_code = False
    for line in re.finditer(r"(?m)^[^\n]+", answer):
        if line[0].startswith("```"):
            in_code = not in_code
            continue
        if not in_code and (heading := _MARKDOWN_HEADING.fullmatch(line[0])):
            yield len(heading[1]), line.span()


def _heading_text_and_citations(heading):
    citations = []

    def take_citation(token):
        if citation := token["citation"]:
            citations.append(citation.strip())
            return "\x00"
        return token[0]

    title = _INLINE_OR_CITATION.sub(take_citation, heading)
    # A final linked attribution and citation buttons decorate the assertion.
    title = re.sub(r"\([ \t]*(?:\x00[ \t]*)+\)|（[ \t]*(?:\x00[ \t]*)+）", " ", title).replace("\x00", " ")
    attribution = re.search(rf"(\([ \t]*(?=\[)(?:{_LINK_OR_CODE.pattern})[ \t]*\)"
        rf"|(?<!\S)(?:{_LINK_OR_CODE.pattern}))\s*$", title)
    if attribution and not _visible_dates(_visible_fragment(attribution[1])):
        title = title[:attribution.start()]
        return title, " ".join(citations), attribution[1]
    return title, " ".join(citations), ""


def _certain_date_owner(heading):
    field = _DATE_FIELD_LABEL.search(heading)
    if not field:
        return None
    before, after = (part.strip(" .:：–—-") for part in (heading[:field.start()], heading[field.end():]))
    certified_before = re.fullmatch(
        rf"(?:{_SOURCE_DATE_CERTAINTY}|{_SOURCE_CONFIRMATION_NOUN}\s+of)"
        r"(?P<owner>(?:\s+(?!(?:about|in|on|around|with|and)\b)[\w-]+)*)|"
        r"(?:已(?:确认|核实)|确切)(?P<chinese>[\u4e00-\u9fff]*)", before, re.I)
    certified_after = re.fullmatch(
        rf"(?:(?:of|for)\s+(?P<owner>.+?)\s+)?"
        rf"(?:(?:{_CONFIRMATION_BE}|{_CONFIRMATION_HAVE}\s+{_CONFIRMATION_ADVERBS}been)\s+)?"
        rf"{_CONFIRMATION_ADVERBS}{_SOURCE_DATE_CERTAINTY}|已(?:确认|核实|证实)", after, re.I)
    if certified_before:
        owner = certified_before["owner"] or certified_before["chinese"] or ""
        if tail := re.fullmatch(r"(?:of|for)\s+(.+)", after, re.I):
            owner = tail[1]
    elif certified_after:
        owner = certified_after["owner"] or before
    else:
        return None
    return owner.strip().casefold()


def _heading_matches_publication(owner, source):
    owner = re.sub(r"['’]s$|的$", "", owner).rstrip()
    return (not owner or owner == " ".join(source.title.casefold().split())
        or re.fullmatch(rf"(?:(?:the|this|current|approved)\s+)?(?:{_DOCUMENT}|assessment)"
            rf"|{_CHINESE_CURRENT_DOCUMENT}", owner, re.I))


def _heading_proves_bare_month(previous, text, numbers, sources):
    if not _MARKDOWN_HEADING.fullmatch(previous) or len(numbers) != 1:
        return False
    number, = numbers
    source = sources.get(number)
    if not _month_source(source):
        return False
    from .wiki_agent import _strip_markdown

    heading, citations, _ = _heading_text_and_citations(previous)
    if citations and set(re.findall(r"\d+", citations)) != {number}:
        return False
    owner = _certain_date_owner(_strip_markdown(heading).rstrip(".:："))
    if owner is None or not _heading_matches_publication(owner, source):
        return False
    short = _SHORT_ARTICLE_DATE.fullmatch(_visible_fragment(text))
    return bool(short and publication_claim_is_supported(_calendar_literal(short["literal"]), source.date))


def _strip_heading_markup(heading):
    from .wiki_agent import _strip_markdown

    return _strip_markdown(heading).rstrip(".:：")


def _date_heading_parts(heading):
    title = _strip_heading_markup(heading)
    field = _DATE_FIELD_LABEL.search(title)
    if not field or title.endswith(("?", "？")):
        return None
    before, after = (part.strip(" .:：–—-").casefold() for part in (title[:field.start()], title[field.end():]))
    # Plain labels and explicit uncertainty can introduce a section without asserting a date.
    if (re.fullmatch(rf"(?:{_CONFIRMATION_BE}\s+)?"
            rf"(?:{_SOURCE_UNRESOLVED_DATE}|pending|tentative|not {_CONFIRMATION_PARTICIPLE}|尚?未(?:确认|核实|证实))",
            after, re.I)
            or re.match(rf"^(?:unconfirmed|unverified|pending|尚?未(?:确认|核实|证实))(?:\b|\s|(?=[\u4e00-\u9fff]))",
                before, re.I)):
        return None
    owner = _certain_date_owner(title)
    return title, before, after, owner


def misleading_summary_date_headings(answer, sources, pending_dates=(), publication_claims=()):
    """Keep date headings neutral unless their same-section evidence proves the claim."""
    headings = tuple(_markdown_headings(answer))
    remaining = iter(headings)
    upcoming = next(remaining, None)
    active = []
    confirmed = {(claim.date_span[0], number) for claim in publication_claims if claim.subject == "current"
        for number in claim.bound if publication_claim_is_supported(claim.date, sources[number].date)}
    proved = set()
    candidates_to_check = {}
    for start, end, numbers in _cited_spans(answer):
        while upcoming and upcoming[1][0] <= start:
            level, span = upcoming
            while active and active[-1][0] >= level:
                active.pop()
            active.append((level, span))
            upcoming = next(remaining, None)
        months = tuple(number for number in numbers if _month_source(sources.get(number)))
        if not months:
            continue
        paragraph = answer[start:end]
        dates = tuple(_calendar_literal(date["literal"]) for date in _visible_dates(_visible_fragment(paragraph)))
        quoted = {number for number in months if _quoted_summary_excerpt(paragraph, sources, (number,))}
        conflicting = {number for number in quoted
            if any(not publication_claim_is_supported(date, sources[number].date) for date in dates)}
        pending = {number for date_start, references in pending_dates
            if start <= date_start < end for number in references if number in months}
        candidates = dict((span, level) for level, span in active)
        # Only actual headings and standalone labels introduce the next paragraph.
        adjacent = re.search(r"(?m)^[ \t]*([^\n]+?)\n(?:[ \t]*\n)*[ \t]*\Z", answer[:start])
        if adjacent and not adjacent[1].startswith(">") and not _visible_dates(adjacent[1]):
            label, _, _ = _heading_text_and_citations(adjacent[1])
            if re.fullmatch(r"\*\*[^*\n]+\*\*", label.strip()) or _certain_date_owner(
                    _strip_heading_markup(label)) is not None:
                candidates.setdefault(adjacent.span(1), None)
        for span, level in sorted(candidates.items()):
            heading, citations, attribution = _heading_text_and_citations(answer[slice(*span)])
            parts = _date_heading_parts(heading)
            if parts is None:
                continue
            title, before, after, owner = parts
            heading_numbers = set(re.findall(r"\d+", citations))
            relevant = set(months) & (heading_numbers or set(months))
            if not relevant:
                continue
            section_end = next((other[0] for depth, other in headings
                if other[0] > span[0] and depth <= level), len(answer)) if level else end
            title_dates = tuple(_calendar_literal(date["literal"]) for date in _visible_dates(_visible_fragment(title)))
            labelled_owner = re.fullmatch(r"(?:of|for)\s+(.+)", after) if not before else None
            label_owner = labelled_owner[1] if labelled_owner else before
            for number in relevant:
                source = sources[number]
                plain = (not after or labelled_owner) and (_heading_matches_publication(label_owner, source)
                    or _RELATED_SUBJECT.fullmatch(label_owner) or _OTHER_DOCUMENT.fullmatch(label_owner)
                    or label_owner in {"数据集", "附录", "附件"})
                if plain:
                    continue
                own = _heading_matches_publication(owner if owner is not None else before, source)
                verified = any(actual == number and span[0] <= position < section_end for position, actual in confirmed)
                quoted_date = number in quoted and bool(dates) and number not in conflicting
                incompatible = any(not publication_claim_is_supported(date, source.date) for date in title_dates)
                key = (span, number)
                if own and not incompatible and (verified or quoted_date and number not in pending):
                    proved.add(key)
                elif key not in candidates_to_check or number in quoted:
                    decorations = " ".join(item for item in (attribution, citations) if item)
                    candidates_to_check[key] = start, number in quoted, decorations
    for (span, number), (start, quoted, decorations) in candidates_to_check.items():
        if (span, number) not in proved:
            yield span, start, {number}, quoted, decorations


def _separator_bounds(raw, match):
    # Masked Markdown next to a join belongs to the adjacent clause.
    start, end = match.span()
    separator = match[0]
    leading = raw[start:start + len(separator) - len(separator.lstrip())]
    trailing = raw[start + len(separator.rstrip()):end]
    return start + len(leading.rstrip()), end - len(trailing.lstrip())


def _coordinated_claim_spans(fragment, raw, dates, titles, boundaries):
    """Keep independent dated clauses local and leave their sentence-level citation intact."""
    start = 0
    for left, right in pairwise(dates):
        if any(left.end() <= boundary.start() < right.start() for boundary in boundaries):
            continue
        left_start, _ = _statement_bounds(fragment, left.start(), left.end())
        left_prefix = _FRONT_CONTRAST.sub("", fragment[max(start, left_start):left.start()]).strip().casefold()
        _, statement_end = _statement_bounds(fragment, right.start(), right.end())
        for join in _COORDINATOR.finditer(fragment, left.end(), right.start()):
            if _inside(join.start(), titles):
                continue
            if join.start() == left.end() and join[0].strip() in {",", "，"} and left_prefix in {"", "on", "in"}:
                continue  # This comma belongs to the date leading its own clause.
            before, after = fragment[join.end():right.start()], fragment[right.end():statement_end]
            field, _ = _publication_field(before, after)
            date_subject = not before.strip() and (_DATE_FIELD_LABEL.search(after) or _CURRENT_DATE_SUBJECT.search(after))
            if field or date_subject or _CLAUSE_SUBJECT.match(fragment, join.end()) or any(
                    join.end() <= title.start() < right.start()
                    and (title.start() == join.end() or _NAMED_ACTIVE_PREFIX.fullmatch(fragment, join.end(), title.start()))
                    for title in titles):
                left_end, right_start = _separator_bounds(raw, join)
                yield start, left_end
                start = right_start
                break
    yield start, len(fragment)


def _local_date_candidates(fragment, raw, patterns, dates, titles, boundaries):
    for start, end in _coordinated_claim_spans(fragment, raw, dates, titles, boundaries):
        openings = [boundary.end() for boundary in boundaries if start < boundary.end() < end]
        for join in _SUBJECT_JOIN.finditer(fragment, start, end):
            preceding = fragment[start:join.start()]
            if not _inside(join.start(), titles) and (join["link"].casefold() in {"while", "whereas"}
                    or re.search(rf"{_ENGLISH_PUBLICATION}|\b{_PUBLIC_APPEARANCE}\b", preceding, re.I)):
                openings.append(join.end())
        for first, last in pairwise([start, *sorted(set(openings)), end]):
            clause = fragment[first:last]
            opener = _FRONT_CONTRAST.match(clause)
            if opener and not _inside(first + opener.start("link"), titles):
                # Expose the subject after the conjunction while keeping its original text offsets.
                clause = " " * opener.end() + clause[opener.end():]
            for (left, right), match in _date_candidates(clause, patterns):
                yield clause, first, left, right, match


def _date_candidates(fragment, patterns):
    """Keep every visible date, attaching any more specific grammatical match."""
    found = {}
    main_clause = _INCIDENTAL_ASIDE.sub(lambda aside: " " * len(aside[0]), fragment)
    main_clause = _PUBLICATION_ADDITION.sub(lambda marker: " " * len(marker[0]), main_clause)
    main_clause = _PUBLICATION_DATE_ASIDE.sub(
        lambda parts: parts["verb"] + " " * len(parts["aside"]), main_clause)
    # Match a predicate after a closed aside to its subject, while also checking dates inside the aside.
    forms = (fragment, main_clause) if main_clause != fragment else (fragment,)
    for pattern in patterns:
        for form in forms:
            for match in pattern.finditer(form):
                found.setdefault(match.span("literal"), match)
    for match in _visible_dates(fragment):
        found.setdefault(match.span("literal"), match)
    return sorted(found.items())


def _statement_bounds(fragment, first, last):
    before = [match for match in _SEPARATOR.finditer(fragment) if match.start() <= first]
    start = before[-1].end() if before else 0
    after = _SEPARATOR.search(fragment, last)
    end = after.start() if after else len(fragment.rstrip())
    return start, end


def cited_publication_dates(answer, sources, question=""):
    """Classify publication assertions separately from their date precision and actual references."""
    from .wiki_agent import _strip_markdown

    sources = {number: PublicationSource(_strip_markdown(source.title), source.identity, source.date, source.summary)
        for number, source in sources.items()}
    titles = {source.title for source in sources.values() if source.title}
    title_keys = {title.casefold() for title in titles}
    title_pattern = _title_expression(titles)
    title_patterns = _named_release_patterns(title_pattern)
    visible_question = _strip_markdown(question).casefold()
    asked_titles = set()
    question_context = visible_question
    if title_pattern:
        known_title = re.compile(rf"(?<!\w)(?:{title_pattern})(?!\w)", re.I)
        asked_titles = {match[0] for match in known_title.finditer(visible_question)}
        # A title can be long or include publication words of its own.
        question_context = known_title.sub("the report", visible_question)
    conversational_question = bool(_APPEARANCE_QUESTION.search(question_context))
    question_mentions_date = conversational_question or bool(_PUBLICATION_QUESTION.search(question_context))
    monthly = {number for number, source in sources.items() if _month_source(source)}
    monthly_titles = {sources[number].title.casefold() for number in monthly if sources[number].title}
    short_answer = question_mentions_date and _SHORT_ARTICLE_DATE.fullmatch(
        _visible_fragment(_INLINE_OR_CITATION.sub(lambda token: "" if token["citation"] else token[0], answer)))
    for start, end, numbers, reference_end in _reference_spans(answer):
        raw = answer[start:end]
        context_start = start
        row_start = answer.rfind("\n", 0, start) + 1
        before = answer[row_start:start]
        if not before:
            body_offset = _list_body_offset(raw)
            start += body_offset
            raw = raw[body_offset:]
        if _quoted_summary_excerpt(raw, sources, numbers):
            continue
        previous = before.rsplit("|", 2)[-2] if before.endswith("|") else (
            answer[:row_start].rstrip().rsplit("\n", 1)[-1] if not before.strip() else "")
        labelled = (_PUBLICATION_HEADING.fullmatch(_strip_markdown(previous))
            or _heading_proves_bare_month(previous, raw, numbers, sources))
        fragment = _visible_fragment(raw)
        dates = _visible_dates(fragment)
        named_spans = tuple(re.finditer(title_pattern, fragment, re.I)) if title_pattern else ()
        boundaries = _sentence_breaks(fragment, (*dates, *named_spans))
        patterns = (*title_patterns, _CURRENT_RELATIVE, *_ARTIFACT_DATES, _AFTER_PUBLICATION,
            _AFTER_DOCUMENT_RELEASE, _AFTER_CURRENT_OBJECT, _BEFORE_PUBLICATION,
            _BEFORE_DOCUMENT_RELEASE)
        if labelled:
            patterns += (_LABELLED_VALUE,)
        for clause, offset, left, right, match in _local_date_candidates(
                fragment, raw, patterns, dates, named_spans, boundaries):
            if _inside(offset + left, named_spans):
                continue
            first, last = _statement_bounds(clause, match.start(), match.end())
            prefix = clause[first:match.start()]
            suffix = clause[right:last]
            spoken_subject, spoken_negative = _appearance_subject(prefix, suffix, title_keys)
            field, lead = _publication_field(clause[first:left], suffix)
            reference = _field_reference(field, lead, title_keys) if field else None
            qualifier = (lead if reference and reference[0] == "current" and reference[1]
                and field.re in (_FIELD_DATE_PREFIX, _CHINESE_FIELD_PREFIX) else prefix)
            groups = match.groupdict()
            # Citation ownership uses the whole sentence, even when the subjects are parsed separately.
            following = next((boundary for boundary in boundaries if boundary.start() >= offset + match.end()), None)
            claim_numbers = () if following and re.search(r"\w", fragment[following.end():]) else numbers
            statement = clause[first:last].strip(" .!?;。！？；")
            literal = match["literal"]
            value = _calendar_literal(literal)
            date_span = start + offset + left, start + offset + right
            visible_statement = " ".join(statement.casefold().split())
            named_month = any(title in visible_statement for title in monthly_titles)
            current = monthly and _CURRENT_DATE_SUBJECT.search(statement)
            day_shaped = (len(value) == 10 or value.startswith("--") and len(value) > 4
                if value else bool(re.search(r"\d", literal)))
            qualified_suffix = _UNCERTAIN_SUFFIX.match(clause[match.end():])
            ancillary = (groups.get("subjects") or reference and reference[0] == "other"
                or _other_reference(spoken_subject or prefix.lstrip()))
            month_source_in_scope = (monthly.intersection(numbers) or named_month
                or (current or qualified_suffix and ancillary) and asked_titles.intersection(monthly_titles))
            needs_source_day_proof = bool(day_shaped and month_source_in_scope)
            check_qualified_month = bool(value and len(value) == 7 and (month_source_in_scope
                or any(sources[number].date and all(sources[number].identity) for number in numbers if number in sources)))
            name = groups.get("named") or (reference[1] if reference and reference[0] == "current" else None)
            title = " ".join(name.casefold().split()) if name else None
            named_references = tuple(number for number in claim_numbers
                if title and number in sources and sources[number].title.casefold() == title)
            qualified_prefix = (spoken_negative or field and field.groupdict().get("negative")
                or _uncertain_date_prefix(qualifier)
                or groups.get("named") and _uncertain_date_prefix(clause[right:match.start("named")]))
            if qualified_prefix and not check_qualified_month:
                # A qualified day still needs a source. Preserve the surrounding stance and citation.
                if needs_source_day_proof and not _quoted_summary_excerpt(statement, sources, claim_numbers):
                    yield PublicationClaim(claim_numbers, (), "unknown", value, date_span, date_span, named_references)
                continue
            if qualified_suffix and not (needs_source_day_proof or check_qualified_month):
                continue
            guarded = False
            if match.re is _VISIBLE_DATE and not field:
                trailing_field = _DATE_FIELD_LABEL.search(suffix)
                comparison = _PUBLICATION_COMPARISON.search(suffix)
                incidental_comparison = False
                if comparison and trailing_field and comparison.end() <= trailing_field.start():
                    link = suffix[:comparison.start()].strip().casefold()
                    incidental_comparison = bool(link and link not in {"is", "was", "是"})
                explicit = (_DATE_FIELD_LABEL.search(prefix) or re.search(_ENGLISH_PUBLICATION, statement, re.I)
                    or question_mentions_date and _SHORT_ARTICLE_DATE.fullmatch(statement))
                if (not explicit and not spoken_subject and not qualified_prefix
                        and needs_source_day_proof and qualified_suffix
                        and _TRAILING_DATE_ASIDE.fullmatch(clause[match.end():last])
                        and _quoted_summary_excerpt(clause[first:match.end()], sources, claim_numbers)):
                    # The cited source proves the complete non-publication fact before the separate aside.
                    continue
                if not explicit or incidental_comparison:
                    matching_month = monthly.intersection(claim_numbers)
                    separately_named = any(number in sources and number not in monthly and sources[number].title
                        and sources[number].title.casefold() in visible_statement for number in claim_numbers)
                    spoken_article = spoken_subject in title_keys or _SPOKEN_ARTICLE_SUBJECT.fullmatch(spoken_subject)
                    separately_named_subject = any(number in sources and number not in monthly and spoken_subject
                        and spoken_subject == sources[number].title.casefold()
                        and (all(sources[number].identity) and publication_claim_is_supported(value, sources[number].date)
                            or not needs_source_day_proof and not all(sources[number].identity))
                        for number in claim_numbers)
                    guarded = (trailing_field or question_mentions_date or spoken_article) and (
                        matching_month or named_month or current) and not incidental_comparison
                    independent = separately_named and not named_month and (
                        separately_named_subject or not needs_source_day_proof and not matching_month)
                    if independent:
                        continue
                    if not guarded or not trailing_field and _OTHER_DATE_PURPOSE.search(statement):
                        if needs_source_day_proof and not _quoted_summary_excerpt(statement, sources, claim_numbers):
                            yield PublicationClaim(claim_numbers, (), "unknown", value, date_span, date_span, ())
                        continue
                    if (needs_source_day_proof or conversational_question) and not spoken_subject and not trailing_field and (
                            _quoted_summary_excerpt(statement, sources, claim_numbers)):
                        continue
            first, last, left, right = first + offset, last + offset, left + offset, right + offset
            if name:
                bound = _source_numbers(claim_numbers, sources, title)
                role = "unknown" if named_references and not bound else "current"
            elif reference:
                role, owner = reference
                bound = _source_numbers(claim_numbers, sources) if role != "unknown" else ()
                if role == "pronoun":
                    role, owner = _pronoun_role(answer, context_start, fragment[:first], sources, claim_numbers, visible_question)
                if role == "other":
                    subject, topic = owner
                    role = _other_date_role(subject, value, sources, claim_numbers, topic, require_proof=needs_source_day_proof)
                    if role == "unknown":
                        bound = ()
            else:
                bound = _source_numbers(claim_numbers, sources)
                possessive = groups.get("possessive") or re.search(r"\bits\s*$", prefix, re.I)
                spoken_pronoun = guarded and spoken_subject == "it"
                pronoun = (spoken_pronoun or (groups.get("subject") or "").casefold() == "it"
                    or _PRONOUN_BEFORE_PUBLICATION.search(_ADDITIVE_MARKER.sub(" ", prefix)))
                if groups.get("subjects"):
                    subjects = _artifact_subjects(match)
                    predicate = (groups.get("predicate") or "").casefold()
                    plural = predicate.startswith("were ")
                    ambiguous = match.re is _ARTIFACT_RELATIVE and plural and len(subjects) == 1
                    if ambiguous:
                        first = offset + max((boundary.end() for boundary in CLAUSE_BOUNDARY.finditer(clause)
                            if offset + boundary.end() <= first), default=0)
                    proved = subjects and all(_other_date_role(subject, value, sources, claim_numbers, qualifier,
                        require_proof=needs_source_day_proof) == "other"
                        for subject, qualifier in subjects)
                    role = "other" if proved and not ambiguous else "unknown"
                elif match.re is _CURRENT_RELATIVE:
                    role = "current"
                elif possessive or pronoun:
                    local = fragment[:first]
                    role, other = _pronoun_role(answer, context_start, local, sources, claim_numbers, visible_question)
                    if spoken_pronoun and role == "current":
                        role = "unknown"
                        spoken_subject = sources[bound[0]].title.casefold() if len(bound) == 1 else ""
                    elif role == "other":
                        subject, qualifier = other
                        role = _other_date_role(subject, value, sources, claim_numbers, qualifier,
                            require_proof=needs_source_day_proof)
                elif (not guarded or not (_DATE_FIELD_LABEL.search(suffix) or _visible_dates(prefix))) and (
                        other := _other_reference(spoken_subject or prefix.lstrip())):
                    subject, qualifier = other
                    if needs_source_day_proof and not spoken_subject:
                        role = "unknown"
                    else:
                        role = _other_date_role(subject, value, sources, claim_numbers, qualifier,
                            require_proof=needs_source_day_proof)
                elif re.search(r"[\"”’'»]\s+(?:was|is|has been|had been)"
                        r"(?:\s+(?:published|released|issued|made public))?(?:\s+(?:on|in))?\s*$",
                        fragment[first:left], re.I):
                    # When all cited dates belong to month-only sources, an unmatched title has no date witness.
                    unmatched = claim_numbers and all(number in sources and len(sources[number].date or "") == 7
                        for number in claim_numbers)
                    role = "unknown" if unmatched or needs_source_day_proof else "other"
                    if role == "unknown":
                        bound = ()
                elif match.re is _VISIBLE_DATE:
                    # An event or dataset subject is not an article publication just because it has a date.
                    other = None if guarded or needs_source_day_proof else (
                        _other_reference(statement) or _other_reference(clause[right - offset:].lstrip(" ,，")))
                    if (short_answer and len(claim_numbers) == 1 and bound
                            and sources[bound[0]].title.casefold() in visible_question):
                        role = "current"
                    elif other:
                        subject, qualifier = other
                        role = _other_date_role(subject, value, sources, claim_numbers, qualifier,
                            require_proof=needs_source_day_proof)
                    elif not guarded and re.search(r"\b(?:warning|workshop|conference|meeting|deadline)\b", statement, re.I):
                        role = ("other" if not needs_source_day_proof or _quoted_summary_excerpt(
                            statement, sources, claim_numbers) else "unknown")
                    else:
                        role = "unknown"
                        if _DATE_FIELD_LABEL.search(prefix) or _SHORT_ARTICLE_DATE.fullmatch(statement):
                            bound = ()
                else:
                    role = "current"
            if (qualified_suffix and needs_source_day_proof) or (qualified_prefix and check_qualified_month):
                # A trailing qualification does not displace a date proved for this subject and citation.
                if role != "other" and not _quoted_summary_excerpt(statement, sources, claim_numbers):
                    supported = (named_references or check_qualified_month and role == "current") and bound and all(
                        publication_claim_is_supported(value, sources[number].date) for number in bound)
                    yield PublicationClaim(claim_numbers, bound if supported else (),
                        "current" if supported else "unknown", value, date_span, date_span, named_references)
                continue
            if role == "current" and not name and not bound and any(number in sources for number in claim_numbers):
                role = "unknown"
            if guarded and role == "unknown":
                bound = _appearance_month_binding(spoken_subject, bound, sources, monthly, asked_titles)
            if role == "unknown" and (needs_source_day_proof or month_source_in_scope and ancillary):
                bound = ()
                # Keep the rest of a compound sentence even when this date cannot be supported.
                after = suffix.rstrip(" \t.!?;。！？；")
                if (_COORDINATOR.search(after) or spoken_subject and after) and not _APPEARANCE_AFTER_DATE.fullmatch(after):
                    yield PublicationClaim(claim_numbers, bound, "unknown", value, date_span, date_span, ())
                    continue
            # A disappearing first clause takes its connector, leaving the next dated claim and citation in place.
            if last == offset + len(clause.rstrip()):
                clause_end = offset + len(clause)
                if join := _COORDINATOR.match(fragment, clause_end):
                    _, last = _separator_bounds(raw, join)
                else:
                    last = len(raw[:clause_end].rstrip())
            elif last < len(fragment) and fragment[last:last + 1] in ".,;!?。！？，；":
                last += 1
            shared_citation = bool(fragment[:first].strip() or fragment[last:].strip())
            yield PublicationClaim(claim_numbers, bound, role, value, date_span,
                (start + first, start + last if shared_citation else reference_end), named_references)


APPROVED_EVIDENCE_HEADING = "### Approved source evidence"
FULL_SOURCE_POINTER = "Open the cited source for the full text."
INCOMPLETE_SYNTHESIS = "No synthesized final answer was returned; this response is incomplete."
AMBIGUOUS_SOURCE = "The request could not be matched to one source. The cited records are shown below."


def is_approved_publication_answer(answer):
    return answer.startswith(APPROVED_EVIDENCE_HEADING + "\n\n")


def publication_answer_numbers(answer):
    return dict.fromkeys(number for _, _, numbers in _cited_spans(answer) for number in numbers)


def meeting_publication_source(title, entity, candidate, fields):
    return PublicationSource(" ".join(title.split())[:300], (entity, candidate), None, event_fields=fields)


def _source_evidence_blocks(number, source):
    """Render public values and source words. The model supplies neither."""
    reference = f" [{number}]"
    pointer = f"{FULL_SOURCE_POINTER}{reference}"
    if source.event_fields and all(source.identity):
        event = f"{number}. **{source.title}**{reference}\n" + "\n".join(source.event_fields)
        return (), event, "", pointer
    dates = []
    if all(source.identity):
        if source.date:
            dates.append(f"Published in {source.date}.{reference}")
        for kind, value in source.change_dates:
            label = "Last updated" if kind == "updated_date" else "Last revised"
            preposition = "on" if len(value) == 10 else "in"
            dates.append(f"{label} {preposition} {value}.{reference}")
    excerpt = source.summary
    quote = f"> {excerpt}{reference}" if excerpt else ""
    first = next(iter(_source_sentences(excerpt)), "").strip()
    # When the full quote does not fit, use only an opening passage without date claims.
    selected = (f"> {first}{reference}" if first and not (
        _visible_dates(first) or _DATE_FIELD_LABEL.search(first)
        or _SOURCE_DATE_QUESTION.search(first) or _CONFIRMATION_PARTICIPLE_RE.search(first)) else "")
    return dates, quote, selected, pointer


def _event_block_pattern(block):
    return re.compile(rf"(?:(?<=\n\n)|\A){re.escape(block)}(?=\n\n|\Z)")


def covers_approved_event_evidence(answer, sources, event_numbers):
    """Require the selected event's complete block and verify each accompanying block."""
    expected = {_source_evidence_blocks(number, source)[1] for number in event_numbers
        if (source := sources.get(number)) and source.event_fields and all(source.identity)}
    return (any(_event_block_pattern(block).search(answer) for block in expected)
        and not unsupported_publication_evidence(answer, sources))


def approved_change_note_block(number, source):
    if source.change_note and all(source.identity):
        return f"Change note: {' '.join(source.change_note.split())} [{number}]"
    return ""


def _unverified_article_dates_block(number, source):
    if not all(source.identity) or source.event_fields:
        return ""
    proved_changes = {kind for kind, _ in source.change_dates}
    missing = ([] if source.date else ["publication date"]) + [
        label for kind, label in (("updated_date", "update date"), ("revision_date", "revision date")) if kind not in proved_changes
    ]
    return f"Unverified in this source: {', '.join(missing)}. [{number}]" if missing else ""


def approved_publication_answer(sources, budget, *, incomplete=False, ambiguous=False, event_allowance=0,
        change_note_numbers=(), date_question_numbers=()):
    """Give each used source an entry before spending the remaining budget on complete quotes."""
    rows = {number: _source_evidence_blocks(number, source) for number, source in sources.items()}
    retained = {number: [*dates, pointer] for number, (dates, _, _, pointer) in rows.items()}
    heading = [APPROVED_EVIDENCE_HEADING]
    if incomplete:
        heading.append(INCOMPLETE_SYNTHESIS)
    if ambiguous:
        heading.append(AMBIGUOUS_SOURCE)
    base = len("\n\n".join(heading))
    used = base + sum(len(block) + 2 for blocks in retained.values() for block in blocks)
    if event_allowance:
        event_size = sum(len(quote) - len(pointer) for number, (_, quote, _, pointer) in rows.items()
            if sources[number].event_fields)
        budget = max(budget, min(event_allowance, used + event_size))
    # Preserve known event dates and participation fields before long prose quotes.
    for number in sorted(rows, key=lambda number: not sources[number].event_fields):
        _, quote, _, pointer = rows[number]
        supplemental = (
            approved_change_note_block(number, sources[number]) if number in change_note_numbers else "",
            _unverified_article_dates_block(number, sources[number]) if number in date_question_numbers else "",
        )
        for block in supplemental:
            if block and used + len(block) + 2 <= budget:
                retained[number].insert(-1, block)
                used += len(block) + 2
        if quote and used + len(quote) - len(pointer) <= budget:
            retained[number][-1] = quote
            used += len(quote) - len(pointer)
    for number, (_, _, selected, pointer) in rows.items():
        if selected and retained[number][-1] == pointer and used + len(selected) + 2 <= budget:
            retained[number].insert(-1, selected)
            used += len(selected) + 2
    return "\n\n".join([*heading, *(block for blocks in retained.values() for block in blocks)])


# Only a complete, source-bound date presentation can assert a date outside an approved quote.
# Keep these forms independent of the wording of an unsupported or conflicting claim.
_RAW_TYPED_PUBLICATION = re.compile(
    rf"(?:(?:(?:{_CURRENT_DOCUMENT}|it)\s+)?(?:(?:was|is)\s+)?(?:{_PUBLICATION_VERB}|{_PUBLIC_APPEARANCE})"
    rf"\s+(?:in|on)\s+{_LITERAL}|(?:the\s+)?{_DATE_FIELD_WORDS}\s*:?\s+{_LITERAL}"
    rf"|{_CHINESE_CURRENT_DOCUMENT}\s*[于在]?\s*{_LITERAL}\s*(?:发布|出版|发表)"
    rf"|{_LITERAL}\s*(?:是|为|為)\s*{_CHINESE_CURRENT_DOCUMENT}的?\s*{_CHINESE_DATE_FIELD}"
    rf"|(?:el informe\s+)?se public[oó]\s+en\s+{_LITERAL})", re.I)


def _approved_raw_publication_part(fragment, numbers, sources):
    from .wiki_agent import _strip_markdown

    visible = _strip_markdown(fragment[_list_body_offset(fragment):])
    records = [sources[number] for number in numbers if number in sources]
    if any(visible and visible == source.summary for source in records):
        return True
    visible = visible.strip(" .。!?！？")
    dates = _visible_dates(visible)
    if len(dates) != 1:
        return False
    date, = dates
    suffix = visible[date.end():]
    # Keep a question about a separate outcome. It adds no affirmative evidence.
    if (_UNCERTAIN_SUFFIX.match(suffix) and _TRAILING_DATE_ASIDE.fullmatch(suffix)
            and not _source_date_uncertain(suffix, "", "")):
        visible = visible[:date.end()]
    return bool(_RAW_TYPED_PUBLICATION.fullmatch(visible)) and any(
        all(source.identity) and publication_claim_is_supported(_calendar_literal(date["literal"]), source.date)
        for source in records)


_FENCED_EVIDENCE = re.compile(r"(?m)^```[^\n]*\n([\s\S]*?)^```[ \t]*(?=\n|$)")


def _approved_structured_publication(body, sources):
    """Verify structured data against the cited source instead of ignoring its presentation."""
    try:
        pairs = json.loads(body, object_pairs_hook=tuple)
    except (ValueError, RecursionError):
        return False
    if not isinstance(pairs, tuple):
        return False
    fields = dict(pairs)
    number = fields.pop("index", None)
    if type(number) is not int or len(fields) + 1 != len(pairs) or not fields:
        return False
    source = sources.get(str(number))
    if not source or not all(source.identity):
        return False
    approved = {"publication_date": source.date, "summary": source.summary}
    return all(approved.get(key) and approved[key] == value for key, value in fields.items())


def unsupported_publication_evidence(answer, sources):
    """Verify each visible assertion either against the approved source or a typed date record."""
    controlled = is_approved_publication_answer(answer)
    rows = {number: _source_evidence_blocks(number, source) for number, source in sources.items()}
    allowed = {block for dates, quote, selected, pointer in rows.values()
        for block in (*dates, quote, selected, pointer) if block}
    allowed.update(note for number, source in sources.items() if (note := approved_change_note_block(number, source)))
    allowed.update(block for number, source in sources.items() if (block := _unverified_article_dates_block(number, source)))
    if controlled:
        blocks = {block.strip() for block in answer.split("\n\n")}
        dates = {date for number in publication_answer_numbers(answer) if number in rows for date in rows[number][0]}
        if not dates <= blocks:
            return True
        allowed.update({INCOMPLETE_SYNTHESIS, AMBIGUOUS_SOURCE, APPROVED_EVIDENCE_HEADING})
    else:
        # Earlier native extractive entry points have fixed framing around independently verified content.
        allowed.update({
            "I found relevant evidence, but no OpenAI API key is configured, so this is a detailed extractive answer.",
            "Direct answer:", "Detailed evidence:", "Findings", "**Findings**", "Approved source",
            "Set OPENAI_API_KEY in .env to enable synthesized detailed answers.",
        })
    for number, source in sources.items():
        if source.event_fields and (block := rows[number][1]):
            answer = _event_block_pattern(block).sub("", answer)
    segments = _FENCED_EVIDENCE.split(answer)
    if any(not _approved_structured_publication(body, sources) for body in segments[1::2]):
        return True
    for block in chain.from_iterable(prose.split("\n\n") for prose in segments[::2]):
        block = block.strip()
        if block in allowed or not block:
            continue
        if controlled:
            return True
        if re.fullmatch(r"#{1,6}[ \t]+[^\n]*[?？][ \t]*", block):
            continue
        lines = "\n".join(line for line in block.splitlines() if line.strip() not in allowed)
        parts = tuple(_reference_spans(lines))
        if not lines.strip() or parts and all(numbers and _approved_raw_publication_part(lines[start:end], numbers, sources)
                for start, end, numbers, _ in parts):
            continue
        return True
    return False


def publication_claim_is_supported(claim, approved):
    if not claim or not approved:
        return False
    if claim.startswith("---"):
        return len(approved) == 10 and claim[3:] == approved[8:]
    if claim.startswith("--"):
        return approved[4:].startswith(claim[1:])
    return claim == approved or len(claim) == 7 and claim == approved[:7]


def _source_quote_number(claim, records):
    """Offer a complete cited source as context, without treating its prose as a date record."""
    if len(claim.references) != 1 or not claim.date:
        return None
    number, = claim.references
    source = records.get(number)
    if _month_source(source) and source.summary and any(
        publication_claim_is_supported(claim.date, value) or publication_claim_is_supported(value, claim.date)
        for match in _visible_dates(source.summary)
        if (value := _calendar_literal(match["literal"]))
    ):
        return number
    return None


def retain_publication_month(text, sources):
    """Resolve or omit a publication assertion using the registered evidence for that assertion."""
    records = {str(source["index"]): publication_source(source, summary=source.get("_publication_summary", ""))
        for source in sources if source.get("published_candidate_sha256")}
    if not any(record.date and len(record.date) == 7 for record in records.values()):
        return text
    question = next((source["_publication_question"] for source in sources if "_publication_question" in source), "")
    dates = tuple(match.span() for match in _visible_dates(_visible_fragment(text)))
    changes = {}
    offered_quotes = {}
    pending_dates = []
    answer_length = len(text)
    claims = tuple(cited_publication_dates(text, records, question))
    for claim in claims:
        if claim.subject == "other":
            continue
        approved = {records[number].date for number in claim.bound if records[number].date}
        if claim.subject == "current" and len(approved) == 1:
            publication_date = next(iter(approved))
            if publication_claim_is_supported(claim.date, publication_date) or len(publication_date) != 7:
                continue
            start, end = claim.date_span
            replacement = publication_date
            literal = text[start:end]
            if any(marker in literal for marker in "年月日号"):
                month = f"{int(publication_date[5:])}月"
                replacement = f"{publication_date[:4]}年{month}" if "年" in literal else month
            preposition = re.search(r"\b(on(?:[ \t]+the)?|el)([ \t]+(?:\*{1,2}|\[|`)?)$", text[:start], re.I)
            if preposition:
                start = preposition.start()
                connector = "en" if preposition[1].casefold() == "el" else "in"
                if preposition[1][0].isupper():
                    connector = connector.capitalize()
                replacement = connector + preposition[2] + replacement
            if len(replacement) <= end - start:
                changes[start, end] = replacement
                continue
        if claim.subject == "unknown" and approved and all(
                publication_claim_is_supported(claim.date, date) for date in approved):
            continue
        pending_dates.append((claim.date_span[0], claim.references))
        start, end = claim.statement_span
        chinese = bool(re.search(r"[\u4e00-\u9fff]", text[start:end]))
        date_only = claim.statement_span == claim.date_span or any(
            start <= left < end and (left, right) != claim.date_span for left, right in dates)
        prefix = text[start:claim.date_span[0]]
        if not date_only and (_COORDINATOR.search(prefix) or re.search(_RELATIVE_CLAUSE, prefix, re.I)):
            # Keep independently meaningful information joined to the dated clause.
            date_only = True
            start, end = claim.date_span
            clause_prefix = text[claim.statement_span[0]:start]
            if connector := re.search(r"\b(?:on|in|el|en)\s+$", clause_prefix, re.I):
                start = claim.statement_span[0] + connector.start()
                pending_date = "(fecha sin confirmar)" if connector[0].strip().casefold() in {"el", "en"} else "(date unclear)"
                if len(pending_date) <= end - start:
                    changes[start, end] = pending_date
                    continue
        if date_only:
            # An ambiguous clause can overlap a separate, supported date in the same sentence.
            start, end = claim.date_span
        sentence = text[start:end]
        # Do not leave the date or borrow an unrelated reference when ownership is unclear.
        notice = "发布日期待核实。" if chinese else "Release date unclear."
        short_notice = "待核实" if chinese else "Unclear."
        if date_only:
            notice = "待核实日期" if chinese else notice.rstrip(".")
            short_notice = short_notice.rstrip(".。")
        leading = " " if sentence[:1].isspace() else ""
        trailing = " " if sentence[-1:].isspace() else ""
        reference = ""
        if number := _source_quote_number(claim, records):
            offered_quotes[number] = records[number].summary
            if any(number in re.findall(r"\d+", citation[0]) for citation in ANSWER_CITATIONS.finditer(sentence)):
                reference = f" [{number}]"
        replacement = leading + notice + reference + trailing
        if len(replacement) > end - start:
            replacement = leading + (short_notice.rstrip(".") if reference else short_notice) + reference + trailing
        if len(replacement) > end - start and reference:
            replacement = leading + short_notice + trailing
        changes[start, end] = replacement if len(replacement) <= end - start else ""
    for span, quote_start, _, full_quote, citations in misleading_summary_date_headings(text, records, pending_dates, claims):
        first, last = span
        reference = f" {citations}" if citations else ""
        original = text[first:last]
        heading = _MARKDOWN_HEADING.fullmatch(original)
        prefix = original[:heading.start(2)] if heading else ""
        label = "Approved source" if full_quote else "Release date"
        limit = last - first - len(prefix) - len(reference)
        replacement = label if len(label) <= limit else "Source"
        if span not in changes or full_quote:
            changes[span] = prefix + (replacement + reference if len(replacement) <= limit else citations)
        if full_quote and not text[quote_start:].lstrip().startswith(">") and len(changes[span]) + 2 <= last - first:
            changes[quote_start, quote_start] = "> "
    selected = {}
    for (start, end), replacement in sorted(changes.items(), key=lambda change: -(change[0][1] - change[0][0])):
        if all(end <= left or start >= right for left, right in selected):
            selected[start, end] = replacement
    for (start, end), replacement in sorted(selected.items(), reverse=True):
        text = text[:start] + replacement + text[end:]
    visible_quotes = {number for start, end, numbers in _cited_spans(text) for number in numbers
        if number in offered_quotes and _quoted_summary_excerpt(text[start:end], records, (number,))}
    for number, summary in offered_quotes.items():
        if number not in visible_quotes:
            quote = f"\n\n> {summary} [{number}]"
            if len(text) + len(quote) <= answer_length:
                text += quote
    return text
