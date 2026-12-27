"""Index of earlier chats by word and meaning, held in memory only.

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

from app.memory.facts import Forgotten
from app.memory.saved import ANY, SAVED
from app.memory.vectors import digest
from app.security.credential_data import contains_credential

PASSAGE_CHARS = 300
MAX_MESSAGE_PASSAGES = 30
MAX_QUERY_TERMS = 24
_TYPICAL_PASSAGES = 50
MAX_EXCHANGE_CHARS = 100_000  # Of one request, and of its reply.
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
    source: str | None = None
    fact: str | None = None


class Known(NamedTuple):
    """A fact with everything the list of remembered things shows."""
    fact: object
    session_id: str
    scope: str
    folder: str | None
    vector: bytes | None


class Exchange(NamedTuple):
    """One request with its reply. The user's words and hers, without tool results."""
    id: str
    session_id: str
    day: str
    request: str
    reply: str


def local_day(said):
    """The user's own calendar day."""
    try:
        moment = datetime.fromisoformat(said)
        return (moment.astimezone() if moment.tzinfo else moment).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return said[:10]


def excerpt(text, query, room):
    """The parts of a long text that match a query, or its beginning."""
    if len(text) <= room:
        return text
    stems = tuple(term[:-2] if len(term) >= 6 else term for term in terms(query))
    size = room // 3
    parts = [text[start:start + size] for start in range(0, len(text), size)]
    def score(part):
        words = terms(part)
        return sum(any(word.startswith(stem) for word in words) for stem in stems)
    scores = [score(part) for part in parts]
    chosen = sorted(sorted(range(len(parts)), key=lambda index: (-scores[index], index))[:3])
    found = ""
    for position, index in enumerate(chosen):
        found += ("" if index == 0 or position and chosen[position - 1] == index - 1 else " … ") + parts[index]
    return (found + ("" if chosen[-1] == len(parts) - 1 else " …")).strip()


def message_key(said, text):
    """Identify one saved message without keeping it."""
    return digest(said + "\0" + text)


def fact_words(text):
    """What a note is about, without the words that every note about the user has."""
    return tuple(term for term in terms(text) if not term.startswith(("user", "felhasznál")))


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
    def __init__(self, forgotten=None):
        self._forgotten = Forgotten() if forgotten is None else forgotten
        self._facts, self._exchange_of = {}, {}
        self._lock = RLock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.executescript("""
            PRAGMA temp_store=MEMORY;
            CREATE TABLE passage(id INTEGER PRIMARY KEY, session TEXT, scope TEXT, folder TEXT, day TEXT, text TEXT, vector BLOB,
                said TEXT, source TEXT, fact TEXT, noted INTEGER);
            CREATE INDEX passage_session ON passage(session);
            CREATE VIRTUAL TABLE words USING fts5(text, content='', contentless_delete=1,
                tokenize='unicode61 remove_diacritics 2');
            CREATE TABLE exchange(id INTEGER PRIMARY KEY, key TEXT UNIQUE, session TEXT, scope TEXT, folder TEXT, said TEXT,
                day TEXT, request TEXT, reply TEXT, listed INTEGER DEFAULT 0);
            CREATE INDEX exchange_session ON exchange(session);
            CREATE VIRTUAL TABLE exchange_words USING fts5(text, content='', contentless_delete=1,
                tokenize='unicode61 remove_diacritics 2');
        """)

    def replace(self, session, *, scope, folder, messages, vectors=None, noted=(), facts=(), exchanges=()):
        """Index (time, text) messages of one conversation, dropping what it held before.

        Return the facts that are still valid: their message exists and they were not forgotten.
        """
        vectors = vectors or {}
        rows, sources = [], set()
        for said, text in messages:
            source = message_key(said, text)
            sources.add(source)
            rows.extend((session, scope, folder, said, vectors.get(digest(part)), part, source, None, source in noted)
                        for part in passages(text))
        facts = [fact for fact in facts if fact.source in sources]
        with self._lock, self._db:
            self._remove(session)
            gone = {row[7] for row in rows if not self._insert(*row)}
            for said, texts, reply in exchanges:
                sources = [message_key(said, text) for text in texts]
                if not gone & set(sources):
                    self._add_exchange(session, scope, folder, said, texts, reply, sources)
            return self._add_facts(session, scope, folder, facts, vectors)

    def _insert(self, session, scope, folder, said, vector, text, source=None, fact=None, noted=True, words=None):
        words = text if words is None else words
        if self._forgotten.covers(said=said, source=source, text=text, vector=vector, fact=fact is not None,
                                  words=fact_words(text) if fact is not None else terms(words)):
            return False
        cursor = self._db.execute("INSERT INTO passage(session, scope, folder, day, vector, text, said, source, fact, noted) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (session, scope, folder, said[:10], vector, text, said, source, fact, noted))
        self._db.execute("INSERT INTO words(rowid, text) VALUES (?, ?)", (cursor.lastrowid, words))
        return True

    def _add_exchange(self, session, scope, folder, said, texts, reply, sources):
        # Its words are only indexed when somebody searches for them.
        row = self._db.execute("INSERT OR IGNORE INTO exchange(key, session, scope, folder, said, day, request, reply) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING id", (digest(session + "\0" + sources[0])[:16], session, scope, folder, said,
            local_day(said), "\n\n".join(texts)[:MAX_EXCHANGE_CHARS], reply[:MAX_EXCHANGE_CHARS])).fetchone()
        if row is not None:
            self._exchange_of.update(((session, source), row[0]) for source in sources)

    def keep_saved(self, items):
        """Hold exactly these saved memories. They belong to no chat."""
        with self._lock, self._db:
            vectors = {digest(text): vector for text, vector in self._db.execute(
                "SELECT text, vector FROM passage WHERE session = ? AND vector IS NOT NULL", (SAVED,))}
            self._remove(SAVED)
            for item in items:
                self._add_facts(SAVED, item.scope, item.folder, [item.fact], vectors)

    def exist(self, identities):
        """Whether all of these facts are still remembered."""
        with self._lock:
            return set(identities) <= {identity for _, identity in self._facts}

    def homes(self, identities):
        """The chats that these facts come from."""
        with self._lock:
            return {session for session, identity in self._facts if identity in identities}

    def _add_facts(self, session, scope, folder, facts, vectors):
        added = []
        for fact in facts:
            if self._insert(session, scope, folder, fact.said, vectors.get(digest(fact.text)), fact.text, fact.source, fact.id,
                            words=" ".join(fact_words(fact.text))):
                self._facts[session, fact.id] = fact
                added.append(fact)
        return added

    def note(self, session, *, scope, folder, sources, facts):
        """Keep the facts of messages that were just read. Return those that may be remembered."""
        with self._lock, self._db:
            present = {source for source, in self._db.execute(
                "SELECT DISTINCT source FROM passage WHERE session = ? AND scope = ? AND folder IS ? AND fact IS NULL",
                (session, scope, folder))}
            self._db.executemany("UPDATE passage SET noted = 1 WHERE session = ? AND source = ? AND fact IS NULL",
                                 [(session, source) for source in sources])
            return self._add_facts(session, scope, folder, [fact for fact in facts if fact.source in present
                                                            and (session, fact.id) not in self._facts], {})

    def unnoted(self, scope, *, messages, chars):
        """The oldest messages that were not read for facts, from the chat with the newest of them."""
        with self._lock:
            newest = self._db.execute("SELECT session, folder FROM passage WHERE scope = ? AND noted = 0 "
                                      "ORDER BY said DESC, id DESC LIMIT 1", (scope,)).fetchone()
            if newest is None:
                return None
            found, size = {}, 0
            for source, said, text in self._db.execute(
                    "SELECT source, said, text FROM passage WHERE session = ? AND noted = 0 ORDER BY id", (newest[0],)):
                if source not in found and (len(found) == messages or size >= chars):
                    break
                size += len(text)
                found.setdefault(source, (source, said, []))[2].append(text)
        return (*newest, [(source, said, " ".join(texts)) for source, said, texts in found.values()])

    def _replaced(self):
        return {identity for fact in self._facts.values() for identity in fact.replaces}

    def known(self, *, scope=None, folder=None, any_folder=True, exclude=()):
        """Current facts, newest first. One that a later message replaced returns if that chat is deleted."""
        with self._lock:
            replaced = self._replaced()
            rows = self._db.execute("SELECT session, fact, scope, folder, vector FROM passage WHERE fact IS NOT NULL "
                "AND (? IS NULL OR scope IN (?, '*')) AND (? OR folder IS ? OR folder = '*') ORDER BY said DESC, id DESC",
                (scope, scope, any_folder, folder)).fetchall()
            return [Known(self._facts[session, identity], session, *rest) for session, identity, *rest in rows
                    if identity not in replaced and session not in exclude]

    def overview(self, **where):
        """The current facts as passages, newest first."""
        return [Passage(item.session_id, item.fact.said[:10], item.fact.text, item.fact.source, item.fact.id)
                for item in self.known(**where)]

    def sample(self, *, scope, folder, any_folder=False, exclude=()):
        """What the user said that was not read for facts yet, a little from every chat before more from one."""
        where, values = self._where(scope, folder, any_folder)
        with self._lock:
            rows = self._db.execute("SELECT session, day, text, source FROM passage p WHERE fact IS NULL "
                f"AND (noted = 0 OR source IS NULL) AND {where} ORDER BY said DESC, id DESC", values).fetchall()
        chats = defaultdict(list)
        for row in rows:
            if row[0] not in exclude:
                chats[row[0]].append(Passage(*row))
        turns = []
        for order, found in enumerate(chats.values()):
            # Statements say more about someone than questions do.
            turns.extend(((only_asks(note.text), position, order), note)
                         for position, note in enumerate(sorted(found, key=lambda note: only_asks(note.text))))
        return [note for _, note in sorted(turns, key=lambda turn: turn[0])]

    def waiting(self, scope):
        """How many messages were not read for facts."""
        with self._lock:
            return self._db.execute("SELECT count(DISTINCT source) FROM passage WHERE scope = ? AND noted = 0",
                                    (scope,)).fetchone()[0]

    def facts_of(self, session):
        with self._lock:
            return [fact for (owner, _), fact in self._facts.items() if owner == session]

    def with_replaced(self, identities):
        """These facts and everything they made outdated, as (session, fact, vector)."""
        with self._lock:
            wanted, pending = set(), list(identities)
            while pending:
                identity = pending.pop()
                if identity not in wanted:
                    wanted.add(identity)
                    pending.extend(item for fact in self._facts.values() if fact.id == identity for item in fact.replaces)
            return [(session, fact, self._db.execute("SELECT vector FROM passage WHERE session = ? AND fact = ?",
                                                     (session, fact.id)).fetchone()[0])
                    for (session, _), fact in self._facts.items() if fact.id in wanted]

    def forget(self, added_after):
        """Drop what was forgotten after the first added_after things. Return the chats that held some of it."""
        with self._lock, self._db:
            rows = self._db.execute("SELECT id, session, said, source, text, vector, fact FROM passage").fetchall()
            return self._drop_forgotten(rows, added_after)

    def _drop_forgotten(self, rows, added_after=0):
        changed = set()
        for identity, session, said, source, text, vector, fact in rows:
            if self._forgotten.covers(said=said, source=source, text=text, vector=vector, fact=fact is not None,
                                      added_after=added_after, words=fact_words(text) if fact is not None else terms(text)):
                self._db.execute("DELETE FROM words WHERE rowid = ?", (identity,))
                self._db.execute("DELETE FROM passage WHERE id = ?", (identity,))
                self._facts.pop((session, fact), None)
                exchange = self._exchange_of.get((session, source)) if fact is None else None
                if exchange is not None:  # The reply to it is about the same thing.
                    self._db.execute("DELETE FROM exchange_words WHERE rowid IN (SELECT id FROM exchange WHERE id = ? AND listed = 1)",
                                     (exchange,))
                    self._db.execute("DELETE FROM exchange WHERE id = ?", (exchange,))
                changed.add(session)
        return changed

    def note_languages(self, session):
        """Add which languages the user wrote one conversation in. It says more than any single topic."""
        with self._lock:
            rows = self._db.execute("SELECT text, scope, folder, said FROM passage WHERE session = ? AND fact IS NULL "
                                    "ORDER BY id DESC", (session,)).fetchall()
        languages = written_languages([row[0] for row in rows[:6]])
        with self._lock, self._db:
            for name in languages:
                text, (_, scope, folder, said) = f"The user writes in {name}.", rows[-1]
                known = self._db.execute("SELECT vector FROM passage WHERE scope = ? AND text = ? AND vector IS NOT NULL",
                                         (scope, text)).fetchone()
                if self._db.execute("SELECT 1 FROM passage WHERE session = ? LIMIT 1", (session,)).fetchone():
                    # Only the language is a search word: "user" and "writes" are not theirs.
                    self._insert(session, scope, folder, said, known and known[0], text, words=name)

    def remove(self, session):
        with self._lock, self._db:
            self._remove(session)

    def _remove(self, session):
        self._db.execute("DELETE FROM words WHERE rowid IN (SELECT id FROM passage WHERE session = ?)", (session,))
        self._db.execute("DELETE FROM passage WHERE session = ?", (session,))
        for key in [key for key in self._facts if key[0] == session]:
            del self._facts[key]
        self._db.execute("DELETE FROM exchange_words WHERE rowid IN (SELECT id FROM exchange WHERE session = ? AND listed = 1)",
                         (session,))
        if self._db.execute("DELETE FROM exchange WHERE session = ?", (session,)).rowcount:
            for key in [key for key in self._exchange_of if key[0] == session]:
                del self._exchange_of[key]

    def has(self, scope):
        with self._lock:
            return self._db.execute("SELECT 1 FROM passage WHERE scope IN (?, '*') LIMIT 1", (scope,)).fetchone() is not None

    def without_vector(self, scope, limit):
        """Newest texts whose meaning is still unknown."""
        with self._lock:
            return [text for text, in self._db.execute(
                "SELECT text FROM passage WHERE scope IN (?, '*') AND vector IS NULL GROUP BY text "
                "ORDER BY max(day) DESC, max(id) DESC LIMIT ?", (scope, limit))]

    def learn(self, scope, vectors):
        """Attach {text: vector}; an empty vector means the text must not be sent. Return the changed chats."""
        changed, rows = set(), []
        with self._lock, self._db:
            for text, vector in vectors.items():
                rows.extend(self._db.execute("UPDATE passage SET vector = ? WHERE scope IN (?, '*') AND text = ? "
                                             "RETURNING id, session, said, source, text, vector, fact", (vector, scope, text)))
            changed.update(row[1] for row in rows)
            # Its meaning can show that a text repeats something forgotten.
            self._drop_forgotten(rows)
        return changed

    def vectors(self, session):
        with self._lock:
            return {digest(text): vector for text, vector in self._db.execute(
                "SELECT text, vector FROM passage WHERE session = ? AND length(vector) > 0", (session,))}

    def contains(self, passage, *, folder, any_folder=False):
        with self._lock:
            return self._db.execute("SELECT 1 FROM passage WHERE session = ? AND day = ? AND text = ? AND (? OR folder IS ? OR folder = '*')",
                                    (*passage[:3], any_folder, folder)).fetchone() is not None

    def find(self, day, text, *, scope):
        """Identify a passage restored from a task checkpoint."""
        with self._lock:
            row = self._db.execute("SELECT session, day, text FROM passage WHERE day = ? AND text = ? AND scope IN (?, '*')",
                                   (day, text, scope)).fetchone()
        return Passage(*row) if row else None

    @staticmethod
    def _where(scope, folder, any_folder):
        where, values = "p.scope IN (?, '*')", [scope]
        if not any_folder:
            where += " AND (p.folder IS ? OR p.folder = '*')"
            values.append(folder)
        return where, values

    def search(self, *queries, scope, folder, any_folder=False, exclude=()):
        """Relevant passages, best first. Return nothing rather than a weak match."""
        where, values = self._where(scope, folder, any_folder)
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
            replaced = self._replaced()
            for identity in candidates:
                passage = Passage(*self._db.execute("SELECT session, day, text, source, fact FROM passage WHERE id = ?",
                                                    (identity,)).fetchone())
                asks, words = only_asks(passage.text), set(terms(passage.text))
                if (passage.session_id in exclude or passage.fact in replaced or asks and words <= asked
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

    def exchanges(self, query, *, scope, folder, any_folder=False, exclude=(), first=None, last=None):
        """Yield earlier exchanges, the best match first, or without a query the newest first. Days are inclusive."""
        where, values = self._where(scope, folder, any_folder)
        where += " AND p.day >= ? AND p.day <= ?"
        values += [first or "", last or "9999"]
        with self._lock:
            score = {}
            if query is not None:
                with self._db:
                    waiting = self._db.execute("SELECT id, request || char(10) || reply FROM exchange WHERE listed = 0").fetchall()
                    self._db.executemany("INSERT INTO exchange_words(rowid, text) VALUES (?, ?)", waiting)
                    self._db.execute("UPDATE exchange SET listed = 1 WHERE listed = 0")
                total = self._db.execute(f"SELECT count(*) FROM exchange p WHERE {where}", values).fetchone()[0]
                score = {identity: 0.6 * value for identity, value in self._words(
                    query.text, total, where, values, table="exchange").items()}
                if query.meaning is not None:
                    allowed = {identity for identity, in self._db.execute(f"SELECT p.id FROM exchange p WHERE {where}", values)}
                    related = defaultdict(float)
                    for session, source, vector in self._db.execute(
                            "SELECT session, source, vector FROM passage WHERE length(vector) > 0 AND source IS NOT NULL "
                            "AND scope = ?", (scope,)):
                        identity = self._exchange_of.get((session, source))
                        if identity in allowed:
                            related[identity] = max(related[identity], sumprod(query.meaning, array("f", vector)))
                    for identity, value in related.items():
                        if value >= RELATED:
                            score[identity] = score.get(identity, 0) + value
                order = sorted(score, key=lambda identity: (score[identity], identity), reverse=True)
            else:
                order = [identity for identity, in self._db.execute(
                    f"SELECT p.id FROM exchange p WHERE {where} ORDER BY p.said DESC, p.id DESC", values)]
        for identity in order:
            with self._lock:
                row = self._db.execute("SELECT key, session, day, request, reply, said FROM exchange WHERE id = ?",
                                       (identity,)).fetchone()
            if row is not None and row[1] not in exclude and not self._gone(row):
                yield Exchange(*row[:5])

    def exchange(self, key, *, scope, folder, any_folder=False, exclude=()):
        """One exchange with the ids of those before and after it in its chat, or None."""
        where, values = self._where(scope, folder, any_folder)
        with self._lock:
            row = self._db.execute(f"SELECT key, session, day, request, reply, said, id FROM exchange p WHERE p.key = ? AND {where}",
                                   (key, *values)).fetchone()
            if row is None or row[1] in exclude or self._gone(row):
                return None
            around = [self._db.execute(f"SELECT key FROM exchange WHERE session = ? AND id {side} ? ORDER BY id {order} LIMIT 1",
                                       (row[1], row[6])).fetchone() for side, order in (("<", "DESC"), (">", "ASC"))]
        return Exchange(*row[:5]), *(item and item[0] for item in around)

    def _gone(self, row):
        """Whether an exchange holds a secret or something the user wanted forgotten."""
        request, reply, said = row[3:6]
        parts = [" ".join(part.split()) for text in (request, reply) for part in _SENTENCE.split(text)]
        return (self._forgotten.mentioned(said, [part for part in parts if part], terms)
                or any(contains_credential(text, commentary=True) for text in (request, reply)))

    def _words(self, text, total, where, values, *, table="passage"):
        """How much of a query's distinctive wording each passage shares."""
        # With few passages every word looks common, so judge rarity as if there were more.
        words = "words" if table == "passage" else "exchange_words"
        size = max(total, _TYPICAL_PASSAGES)
        weight, matched, possible = defaultdict(float), defaultdict(int), 0.0
        for term in terms(text)[:MAX_QUERY_TERMS]:
            rows = self._db.execute(
                f"SELECT p.id FROM {words} JOIN {table} p ON p.id = {words}.rowid WHERE {words} MATCH ? AND {where}",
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
            self._facts.clear()
            self._exchange_of.clear()
            self._db.close()
