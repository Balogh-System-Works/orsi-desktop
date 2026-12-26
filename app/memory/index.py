"""Index of the user's own earlier messages by word and meaning, held in memory only.

The text index is never written to disk. The saved conversations stay the source of
truth: it is rebuilt from them after an unlock and discarded at the next lock.
"""
from array import array
from collections import defaultdict
from datetime import datetime, timezone
from math import exp, log, sumprod
import re
import sqlite3
from threading import RLock
from typing import NamedTuple

from app.memory.vectors import digest
from app.security.credential_data import contains_credential

PASSAGE_CHARS = 300
MAX_MESSAGE_PASSAGES = 30
MAX_QUERY_TERMS = 24
_TYPICAL_PASSAGES = 50
_WORD = re.compile(r"[^\W_]+")
_POSSESSIVE = re.compile(r"['’]s\b")
_CODE = re.compile(r"```.*?(?:```|\Z)", re.S)
# "Mr. Bean", "J. Smith" and "e.g. this" stay whole.
_SENTENCE = re.compile(r"(?<!\bMr\.)(?<!\bMrs\.)(?<!\bMs\.)(?<!\bDr\.)(?<!\bSt\.)(?<!\bProf\.)(?<!\b\w\.)"
                       r"(?<=[.!?…])\s+|\n+", re.I)
# Cosine similarity. A LEAD shows that memory has something on the subject, and then weaker
# clues count too. Below UNRELATED even a shared word is a coincidence.
LEAD, RELATED, UNRELATED = 0.22, 0.16, 0.12
_REMEMBER = re.compile(r"\b(?:remember|keep in mind|emlékez\w*|jegyezd\w*)\b", re.I)
_COMMON = frozenset("""
a about after again all also am an and any are aren as at back be because been before being but by can cant could did
didnt do does doesnt doing dont down each else even every few for from get give go going good got had has have having he
hello help her here hers hey hi him his how i id if ill im in into is isnt it its ive just keep know let lets like look
make many may me might more most much must my need new no not now of off ok okay on one only or other our out over please
put really right said same say see set she should show so some still such take tell than thank thanks that thats the their
them then there these they thing things think this those through to too try up us use used using very want was wasnt way
we well were what whats when where which while who whom whose why will with wont work would yes yet you your youre yours
az azt azok azért abban ahhoz akkor ami amit amely arra attól be benne csak de egy ehhez el ennek erre és ez ezt ezek
fel ha hogy hogyan igen is itt ki kell kérlek köszi köszönöm le legyen lehet ma már meg még mert mi miért mit mind mint
most nagyon ne nem nekem neked olyan ott pedig s se sem szia tudsz úgy vagy vagyok van volt
""".split())
# "My cat is called" is about the cat. These words match, but rarely decide alone.
_WEAK = frozenset("""called calls name named names nickname favorite favourite kind type number
hívják hívnak neve nevem neved nevű kedvenc szám száma""".split())


class Query(NamedTuple):
    """One way to look for notes: the request itself, or what led to it."""
    text: str
    meaning: array | None = None
    weight: float = 1.0


class Passage(NamedTuple):
    session_id: str
    day: str
    text: str


def terms(text):
    """Distinct meaningful words in order. Common words never decide relevance."""
    words = _WORD.findall(_POSSESSIVE.sub("", text.casefold()).replace("'", "").replace("’", ""))
    return tuple(dict.fromkeys(word for word in words
        if word not in _COMMON and (len(word) > 2 or any(c.isdigit() for c in word))))


def passages(text):
    """Short passages worth recalling. Code and messages with a secret are left out."""
    if text.startswith("/"):
        text = text.partition(" ")[2]
    found, current = [], ""
    for sentence in _SENTENCE.split(_CODE.sub("\n", text)):
        sentence = " ".join(sentence.split())
        if not sentence:
            continue
        for start in range(0, len(sentence), PASSAGE_CHARS):
            part = sentence[start:start + PASSAGE_CHARS]
            if current and len(current) + len(part) >= PASSAGE_CHARS:
                found.append(current)
                current = ""
            current = f"{current} {part}".strip()
    found.append(current)
    # Check the whole message: a split must not separate a label from its secret.
    if contains_credential(text, commentary=True):
        return ()
    return tuple(part for part in found if terms(part) and len(part.split()) > 1)[:MAX_MESSAGE_PASSAGES]


def only_asks(text):
    """A question can reveal a fact, but a statement is better evidence."""
    return all(part.endswith("?") and not _REMEMBER.search(part) for part in _SENTENCE.split(text))


def written_languages(texts):
    """Languages the user clearly writes in. One plain-letter guess is not enough evidence."""
    from app.conversation.language_detection import detect_language
    from app.conversation.response_language import RESPONSE_LANGUAGES
    names = {language.code: language.name for language in RESPONSE_LANGUAGES[1:]}
    evidence = defaultdict(int)
    for text in texts:
        letters = [c for c in text if c.isalpha()]
        if len(letters) < 25 or len(text.split()) < 4:
            continue
        code = detect_language(text)
        if code in names:
            evidence[names[code]] += 2 if code == "en" or any(not c.isascii() for c in letters) else 1
    return tuple(name for name, value in evidence.items() if value >= 2)


def _pattern(term):
    # Match simple endings in English and Hungarian without a language model.
    if len(term) >= 6:
        return f'"{term[:-2]}"*'
    stem = term.removesuffix("s") if len(term) > 3 else term
    return f'"{stem}"*' if len(stem) > 3 else f'"{stem}" OR "{stem}s"'


def _recency(day, now):
    try:
        age = (now - datetime.fromisoformat(day).replace(tzinfo=timezone.utc)).days
    except ValueError:
        return 0.0
    return exp(-max(0, age) / 180)


class MemoryIndex:
    def __init__(self):
        self._lock = RLock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.executescript("""
            PRAGMA temp_store=MEMORY;
            CREATE TABLE passage(id INTEGER PRIMARY KEY, session TEXT, scope TEXT, folder TEXT, day TEXT, text TEXT, vector BLOB);
            CREATE INDEX passage_session ON passage(session);
            CREATE VIRTUAL TABLE words USING fts5(text, content='', contentless_delete=1,
                tokenize='unicode61 remove_diacritics 2');
        """)

    def replace(self, session, *, scope, folder, messages, vectors=None):
        """Index (day, text) messages of one conversation, dropping what it held before."""
        vectors = vectors or {}
        rows = [(session, scope, folder, day, vectors.get(digest(part)), part)
                for day, text in messages for part in passages(text)]
        with self._lock, self._db:
            self._remove(session)
            for row in rows:
                cursor = self._db.execute(
                    "INSERT INTO passage(session, scope, folder, day, vector, text) VALUES (?, ?, ?, ?, ?, ?)", row)
                self._db.execute("INSERT INTO words(rowid, text) VALUES (?, ?)", (cursor.lastrowid, row[-1]))

    def note_languages(self, session):
        """Add which languages the user wrote one conversation in. It says more than any single topic."""
        with self._lock:
            rows = self._db.execute("SELECT text, scope, folder, day FROM passage WHERE session = ? ORDER BY id DESC",
                                    (session,)).fetchall()
        languages = written_languages([row[0] for row in rows[:6]])
        with self._lock, self._db:
            for name in languages:
                text, (_, scope, folder, day) = f"The user writes in {name}.", rows[-1]
                known = self._db.execute("SELECT vector FROM passage WHERE scope = ? AND text = ? AND vector IS NOT NULL",
                                         (scope, text)).fetchone()
                if self._db.execute("SELECT 1 FROM passage WHERE session = ? LIMIT 1", (session,)).fetchone():
                    cursor = self._db.execute(
                        "INSERT INTO passage(session, scope, folder, day, vector, text) VALUES (?, ?, ?, ?, ?, ?)",
                        (session, scope, folder, day, known and known[0], text))
                    # Only the language is a search word: "user" and "writes" are not theirs.
                    self._db.execute("INSERT INTO words(rowid, text) VALUES (?, ?)", (cursor.lastrowid, name))

    def remove(self, session):
        with self._lock, self._db:
            self._remove(session)

    def _remove(self, session):
        self._db.execute("DELETE FROM words WHERE rowid IN (SELECT id FROM passage WHERE session = ?)", (session,))
        self._db.execute("DELETE FROM passage WHERE session = ?", (session,))

    def has(self, scope):
        with self._lock:
            return self._db.execute("SELECT 1 FROM passage WHERE scope = ? LIMIT 1", (scope,)).fetchone() is not None

    def without_vector(self, scope, limit):
        """Newest texts whose meaning is still unknown."""
        with self._lock:
            return [text for text, in self._db.execute(
                "SELECT text FROM passage WHERE scope = ? AND vector IS NULL GROUP BY text "
                "ORDER BY max(day) DESC, max(id) DESC LIMIT ?", (scope, limit))]

    def learn(self, scope, vectors):
        """Attach {text: vector}; an empty vector means the text must not be sent. Return the changed chats."""
        changed = set()
        with self._lock, self._db:
            for text, vector in vectors.items():
                changed.update(session for session, in self._db.execute(
                    "UPDATE passage SET vector = ? WHERE scope = ? AND text = ? RETURNING session", (vector, scope, text)))
        return changed

    def vectors(self, session):
        with self._lock:
            return {digest(text): vector for text, vector in self._db.execute(
                "SELECT text, vector FROM passage WHERE session = ? AND length(vector) > 0", (session,))}

    def contains(self, passage, *, folder, any_folder=False):
        with self._lock:
            return self._db.execute("SELECT 1 FROM passage WHERE session = ? AND day = ? AND text = ? AND (? OR folder IS ?)",
                                    (*passage, any_folder, folder)).fetchone() is not None

    def find(self, day, text, *, scope):
        """Identify a passage restored from a task checkpoint."""
        with self._lock:
            row = self._db.execute("SELECT session, day, text FROM passage WHERE day = ? AND text = ? AND scope = ?",
                                   (day, text, scope)).fetchone()
        return Passage(*row) if row else None

    def search(self, *queries, scope, folder, any_folder=False, exclude=()):
        """Relevant passages, best first. Return nothing rather than a weak match."""
        where, values = "p.scope = ?", [scope]
        if not any_folder:
            where += " AND p.folder IS ?"
            values.append(folder)
        with self._lock:
            total = self._db.execute(f"SELECT count(*) FROM passage p WHERE {where}", values).fetchone()[0]
            if not total:
                return ()
            related, relevant = {}, {}
            meanings = [query for query in queries if query.meaning is not None]
            if meanings:
                for identity, vector in self._db.execute(
                        f"SELECT p.id, p.vector FROM passage p WHERE length(p.vector) > 0 AND {where}", values):
                    vector = array("f", vector)
                    related[identity] = max(query.weight * sumprod(query.meaning, vector) for query in meanings)
            for query in queries:
                for identity, value in self._words(query.text, total, where, values).items():
                    relevant[identity] = max(relevant.get(identity, 0), query.weight * value)
            # Meaning decides where it is known. Words cover the rest and break near ties.
            closest = max(related.values(), default=0)
            candidates = set() if closest < LEAD else {
                identity for identity, value in related.items() if value >= max(RELATED, 0.45 * closest)}
            candidates |= {identity for identity in relevant if related.get(identity, 1) >= UNRELATED}
            now, ranked, asked = datetime.now(timezone.utc), [], set(terms(queries[0].text))
            for identity in candidates:
                passage = Passage(*self._db.execute("SELECT session, day, text FROM passage WHERE id = ?",
                                                    (identity,)).fetchone())
                asks, words = only_asks(passage.text), set(terms(passage.text))
                if (passage.session_id in exclude or asks and words <= asked
                        or identity not in related and len(words) < 2):
                    continue
                value = relevant.get(identity, 0)
                score = related[identity] + 0.15 * value if identity in related else 0.5 * value
                ranked.append((score + 0.05 * _recency(passage.day, now) - 0.1 * asks, identity, passage))
        # Repeating the request itself would add nothing.
        found, seen = [], {" ".join(queries[0].text.split()).casefold()}
        for _, _, passage in sorted(ranked, reverse=True):
            key = passage.text.casefold()
            if key not in seen:
                seen.add(key)
                found.append(passage)
        return tuple(found)

    def _words(self, text, total, where, values):
        """How much of a query's distinctive wording each passage shares."""
        # With few passages every word looks common, so judge rarity as if there were more.
        size = max(total, _TYPICAL_PASSAGES)
        weight, matched, possible = defaultdict(float), defaultdict(int), 0.0
        for term in terms(text)[:MAX_QUERY_TERMS]:
            rows = self._db.execute(
                f"SELECT p.id FROM words JOIN passage p ON p.id = words.rowid WHERE words MATCH ? AND {where}",
                (_pattern(term), *values)).fetchall()
            rarity = log(1 + (size - len(rows) + 0.5) / (len(rows) + 0.5)) * (0.25 if term in _WEAK else 1)
            # An unknown word says little about relevance, but still weakens a lone match.
            possible += rarity if rows else rarity / 2
            for (identity,) in rows:
                weight[identity] += rarity
                matched[identity] += 1
        return {identity: value / possible for identity, value in weight.items()
                if value / possible >= (0.4 if matched[identity] == 1 else 0.25 if matched[identity] == 2 else 0.15)}

    def close(self):
        with self._lock:
            self._db.close()
