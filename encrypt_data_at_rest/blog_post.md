# Encrypting Data at Rest in Django — one custom field, zero rewrites
How I retrofitted an existing code base with a `SecretField`, what broke along the way, and why your `.env` is not a vault

![Gemini_Generated_Image.jpeg](Gemini_Generated_Image.jpeg)

---

**TL;DR:** Encrypting data was always important — but now is definitely the time to encrypt your data at rest. With AI-assisted attacks, the time between "exposed database dump" and "fully extracted, sorted, and sold personal data" has collapsed from weeks to minutes. The good news: in Django you don't need a rewrite. A custom model field built on `cryptography.fernet` turns `models.CharField` into `SecretCharField` with a one-line change per column. The bad news: the *field* is the easy part. Lookups, uniqueness, ordering, forms, and key storage are where the real work hides. I'll walk through all of it, including the parts I'd do differently — and at the end there's an agent definition that does the migration for you, so you don't have to.

---

## 1. Why now?

The threat model changed, quietly.

Five years ago, a leaked PostgreSQL dump meant someone had to sit down, understand your schema, and write scripts to extract something sellable. That friction protected a lot of small projects by pure obscurity.

That friction is gone. Point an LLM at a `.dump` file and ask for "all email addresses with birthdays and phone numbers as CSV" — done before your coffee is cold. Attack tooling scales the same way: credential stuffing, reconnaissance, exploit chaining — all cheaper, all faster, all automated.

Encrypting data **at rest** doesn't stop the breach. It makes the breach *worthless*. A dump full of `gAAAAABn...` tokens without the key is noise.

The project I used as a guinea pig is a small Django app that manages the members and attendance lists of a sports club. Names, birthdays, phone numbers, emails, free-text notes — classic personal data, classic GDPR exposure, classic "it's just a hobby project" excuse. Exactly the kind of system nobody encrypts.

---

## 2. The 10-second demo

Before:

```python
class Member(BaseModel):
    fore_name = models.CharField(max_length=255)
    sure_name = models.CharField(max_length=255)
    birthday = models.DateField(null=True, blank=True)
    phone = models.CharField(max_length=255, null=True, blank=True)
    email = models.EmailField(null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
```

After:

```python
class Member(BaseModel):
    fore_name = SecretCharField(max_length=255)
    sure_name = SecretCharField(max_length=255)
    birthday = SecretDateField(null=True, blank=True)
    phone = SecretCharField(max_length=255, null=True, blank=True)
    email = SecretEmailField(null=True, blank=True)
    notes = SecretTextField(null=True, blank=True)
```

`makemigrations`, `migrate`, run a one-off command to encrypt what's already there, deploy. The columns stay `varchar`/`text`, the ORM keeps working, and this is what the database sees from now on:

```
 id | fore_name
----+------------------------------------------------------------------------------------------------
  1 | gAAAAABpR3xk1Yk2Qm0d9pQ3jXb7wW4v0Z3H0mYyF2Q1gTz8l7bq2JkqX1xN0cPz4m5n2z9hGk6fYt0r...
```

That's the pitch. Now the honest part.

---

## 3. The building blocks

### 3.1 Fernet — boring on purpose

I used [Fernet](https://cryptography.io/en/latest/fernet/) from the `cryptography` package. It's AES‑128‑CBC + HMAC‑SHA256, authenticated, timestamped, with a single symmetric key. You cannot pick a bad mode, forget the IV, or skip the MAC — the API doesn't let you. For "encrypt a column" that is exactly the right amount of flexibility: none.

```python
# security/encryption.py
from cryptography.fernet import Fernet
from django.conf import settings

def fernet_encrypt(val: str) -> str:
    fernet = Fernet(settings.CRYPTO_KEY.encode())
    return fernet.encrypt(val.encode()).decode()
```

```python
# security/decrypt.py
def fernet_decryption(val: str, raise_error: bool = False) -> str:
    if not val:
        return val
    fernet = Fernet(settings.CRYPTO_KEY.encode())
    try:
        return fernet.decrypt(val.encode()).decode()
    except InvalidToken:
        if raise_error:
            raise
        return val  # legacy plaintext — see 4.1
```

### 3.2 `Secret` — the value object that refuses to leak

The field never hands you a plain string. It hands you a `Secret`:

```python
class Secret:
    __slots__ = ["value", "return_type", "return_type_format"]

    def get_secret_value(self, *, raise_error: bool = False) -> str | None:
        return self._format_response(fernet_decryption(self.value, raise_error))

    def __eq__(self, other):
        if isinstance(other, Secret):
            other = other.get_secret_value()
        return self.get_secret_value() == other

    def __str__(self):
        return "*****"

    def __repr__(self):
        return "*****"
```

Two design decisions here that paid off immediately:

- **`__str__` and `__repr__` return `*****`.** Every `print(member.email)`, every f-string in a log line, every Sentry breadcrumb, every Django admin `list_display` column that nobody thought about — masked by default. You have to *ask* for the value via `get_secret_value()`. Decryption becomes a visible, greppable call site.
- **`__eq__` decrypts.** `member.email == "foo@bar.de"` still works in Python land. That kept a surprising amount of existing business logic untouched.

`return_type` / `return_type_format` exist because Fernet only speaks bytes. A `SecretDateField` stores `"1990-04-01"` encrypted and gives you back a `datetime.date`. Same trick for `datetime`.

### 3.3 `SecretField` — a mixin, not a fork

The field itself is a mixin that sits in front of a normal Django field:

```python
class SecretField:
    descriptor_class = SecretAttribute

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.plain_max_length = self.max_length
        if self.max_length is not None:
            self.max_length = calculate_min_required_length(self.max_length)

    def from_db_value(self, value, expression, connection) -> Secret | None:
        if value is None:
            return value
        try:
            fernet_decryption(value, raise_error=True)   # does our key open it?
        except InvalidToken:
            if could_be_fernet(value):       # token, but not ours → keep as is
                return Secret(value)
            return Secret.new(value)         # legacy plaintext → encrypt on read
        return Secret(value)

    def get_prep_value(self, value: str | Secret | None) -> str | None:
        if value is None:
            return value
        if isinstance(value, str):
            return fernet_encrypt(value)
        return value.value                   # already a Secret → pass through

    def to_python(self, value):
        if isinstance(value, Secret) or value is None:
            return value
        if self.plain_max_length is not None and len(value) > self.plain_max_length:
            raise ValidationError(f"Value is longer than {self.plain_max_length} characters")
        return Secret.new(value)


class SecretCharField(SecretField, models.CharField): ...
class SecretTextField(SecretField, models.TextField): ...
class SecretEmailField(SecretField, models.EmailField): ...
```

Three details worth knowing:

**`max_length` lies — twice.** A Fernet token is roughly 57 bytes of overhead plus the padded payload, then base64. A `max_length=255` column can't hold the ciphertext of a 255-character string. So the field keeps `plain_max_length` for validation and forms, and computes the *real* column length for the database:

```python
def calculate_min_required_length(max_chars: int, *, ascii_only: bool = False) -> int:
    expected_byte_length = max_chars if ascii_only else max_chars * 4   # worst-case UTF-8
    raw_bytes = 57 + expected_byte_length + (16 - (expected_byte_length % 16))
    return 4 * ((raw_bytes + 2) // 3)                                    # base64
```

`deconstruct()` writes `plain_max_length` back into migrations, so your migration files still read `max_length=255` and don't drift every time you touch the formula.

**`descriptor_class`.** Django's `DeferredAttribute` is what runs when you do `member.email = "x"`. Overriding it with one that calls `to_python()` means assignment immediately wraps the string into a `Secret`. No window where a plain value sits on the instance.

**`from_db_value` self-heals — carefully.** Any row that still contains plaintext gets wrapped and encrypted on the next save. That's what made the migration a non-event — see below.

My first version of that check was `value.startswith("gAAAAA")`. It works until someone stores a note that starts with exactly those six characters, or — much more likely — until a key rotation goes sideways and a valid token from the *old* key gets treated as plaintext and encrypted a second time. Double-encrypted data is still data, but it's data you'll never get back without noticing.

So now the field does the honest thing first: try to decrypt. If that fails, decide whether the blob *looks* like a Fernet token before touching it:

```python
MIN_FERNET_BYTES = 73   # version + timestamp + IV + one AES block + HMAC

def could_be_fernet(val: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(val.encode("ascii"))
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return False
    if base64.urlsafe_b64encode(raw).decode("ascii") != val:   # canonical base64 only
        return False
    if len(raw) < MIN_FERNET_BYTES:
        return False
    return raw[0] == 0x80                                       # Fernet version byte
```

That's where `gAAAAA` comes from, by the way: it's just `0x80` followed by a timestamp that starts with zero bytes, run through base64. Checking the decoded byte is the same idea, done properly — plus a length check and a round-trip check so a random string that happens to be valid base64 doesn't pass. A token we can't open is left alone and waits for the right key. Plaintext gets wrapped. Nothing gets encrypted twice.

---

## 4. The migration — "easy" in quotes

### 4.1 Encrypting what's already there

No `RunPython` migration needed. Because `from_db_value` wraps legacy plaintext and `get_prep_value` encrypts on write, a management command that just re-saves every row does the job:

```python
SECRET_FIELDS = ("fore_name", "middle_name", "birthday", "phone", "email", "notes")

class Command(BaseCommand):
    def handle(self, *args, **options):
        with transaction.atomic():
            for obj in Member.objects.all():
                obj.save(update_fields=SECRET_FIELDS)
```

### 4.2 Key rotation — plan it on day one

If you can't rotate the key, you don't have encryption, you have a time bomb. And rotation is harder than "decrypt with old, encrypt with new" — while the command runs, the database holds tokens from *two* key generations, and every code path that touches a `Secret` in the meantime (`__eq__`, admin, `from_db_value`) has to be able to open both.

`cryptography` already solves this — it's called `MultiFernet`, and it's built for exactly this case. You give it a list of keys; it encrypts with the first and tries all of them for decryption. So the whole app goes through one small holder instead of calling `Fernet(settings.CRYPTO_KEY)` directly:

```python
# security/utils.py
class SecurityUtil:
    keys: list[Fernet]

    def __init__(self):
        self.keys = [Fernet(settings.CRYPTO_KEY.encode())]

    def get_fernet(self) -> MultiFernet:
        return MultiFernet(self.keys)

FERNET_UTIL = SecurityUtil()
```

`fernet_encrypt` and `fernet_decryption` call `FERNET_UTIL.get_fernet()`. In normal operation the list has one key. The rotation command adds the old one — *second*, because order decides what new tokens get encrypted with — and then lets `MultiFernet.rotate()` do the work:

```python
def fernet_rotated(val: str, old_key: str) -> str:
    if settings.CRYPTO_KEY == old_key:
        raise ValueError("old key and current key are identical")
    return FERNET_UTIL.get_fernet().rotate(val.encode()).decode()


# management command
FERNET_UTIL.keys = [
    Fernet(settings.CRYPTO_KEY.encode()),  # new key first → used for encryption
    Fernet(old_key.encode()),              # old key second → only for decryption
]
with transaction.atomic():
    for obj in Member.objects.all():
        for attr in SECRET_FIELDS:
            getattr(obj, attr).rotated_value(old_key)
        obj.save(rotation_only=True)
```

Two things fall out of this for free. The command can crash halfway and you just run it again: tokens already rotated decrypt with the first key, the rest with the second, `rotate()` doesn't care. And `from_db_value` — remember, it tries to decrypt first — opens *both* generations during the run, so the admin keeps working while rotation is in progress. No maintenance window.

Note the `rotation_only=True` flag I had to add to `Member.save()` — the normal save path normalizes names (`.lower().title()`), and you don't want a rotation run silently rewriting data. Small thing, easy to miss, annoying to debug.

---

## 5. What actually broke

This is the section I wish every "encrypt your Django fields in 5 minutes" article had.

### 5.1 You lose the database

Fernet is **non-deterministic** — the same plaintext yields a different token every time (random IV + timestamp). That's a security feature and an ORM disaster:

| ORM feature | Plain field | `SecretField` |
|---|:---:|:---:|
| `filter(email="x")` | ✅ | ❌ |
| `filter(name__icontains="x")` | ✅ | ❌ |
| `order_by("sure_name")` | ✅ | ❌ (sorts ciphertext) |
| `unique_together` on the column | ✅ | ❌ (never collides) |
| DB index | ✅ | useless |
| `values()` / `values_list()` | str | `Secret` (via `from_db_value`) |

Every one of these existed in my code base. Concretely:

```python
# before
class Meta:
    unique_together = (("fore_name", "sure_name", "email"),)
    ordering = ("sure_name", "fore_name")

# after — uniqueness and ordering moved to non-secret columns
class Meta:
    unique_together = (("kind", "gender", "member_id"),)
    ordering = ("-kind__prio",)
```

The admin search box was the painful one. `Q(fore_name__icontains=q)` became a Python-side scan:

```python
@lru_cache
def matches_name_part(search_name: str, surename: Secret, forename: Secret) -> bool:
    return search_name in surename.get_secret_value() or search_name in forename.get_secret_value()

def get_queryset(self, request):
    queryset = Member.objects.select_related("kind").all()
    if search_name := request.GET.get("q"):
        ids = [
            row["id"]
            for row in queryset.values("id", "sure_name", "fore_name")
            if matches_name_part(search_name, row["sure_name"], row["fore_name"])
        ]
        queryset = queryset.filter(id__in=ids)
    return queryset
```

For a few hundred members this is fine. For a few hundred thousand it's not — then you need a **blind index** (store an HMAC of the normalized value in a separate column and filter on that). I didn't need it yet; I'm flagging it so you know where the ceiling is.

### 5.2 Everything that did `.get(name=...)`

Sync code against an external member API did `Member.objects.get(fore_name=..., sure_name=...)`. That now goes through a helper that decrypts and compares in Python:

```python
@classmethod
def get_member(cls, **kwargs) -> "Member | None":
    for member in Member.objects.all():
        if all(
            (getattr(member, k).get_secret_value() if isinstance(getattr(member, k), Secret) else getattr(member, k)) == v
            for k, v in kwargs.items()
        ):
            return member
    return None
```

Ugly? Yes. Explicit? Also yes. Every place that needs plaintext now says so.

### 5.3 Forms and templates

Django forms hand `Secret` objects to widgets that expect strings. One mixin fixes the form side:

```python
class SecretFormFieldMixin:
    def to_python(self, value):
        if isinstance(value, Secret):
            value = value.get_secret_value()
        return super().to_python(value)
```

Templates got a `display_secret` filter, and — this is the part I'd argue is a *feature*, not a workaround — a permission layer on top. Being forced to make every decryption explicit meant I could gate them:

```python
@admin.display(description="Bemerkungen")
def notes_info(self, obj: Member):
    if in_required_groups(self.request.user, "club_admin", "read_notes"):
        return obj.notes.get_secret_value()[:20] + "..."
    return str(obj.notes)   # "*****"
```

A trainer who checks attendance sees `*****` in the birthday column. The board member who does the age statistics sees the date. Before the refactor, everyone with admin access saw everything — because nothing ever forced me to think about it.

### 5.4 The `hasattr(x, "get_secret_value")` smell

You'll see this pattern in my model:

```python
@cached_property
def forename(self) -> str | None:
    if hasattr(self.fore_name, "get_secret_value"):
        return self.fore_name.get_secret_value(raise_error=True)
    return self.fore_name
```

It exists because during the transition (and in some test fixtures) the attribute can still be a plain string. Once the whole code base is migrated, this collapses to a one-liner. I'm leaving it in for now; I'm telling you so you don't copy it as gospel.

---

## 6. Your `.env` is not a vault

Here's the uncomfortable part. The field above reads the key like this:

```python
CRYPTO_KEY = os.environ.get("CRYPTO_KEY", "")
```

That's what 90% of tutorials do, and it's the weakest link in the whole chain. An environment variable:

- is visible to **every process** in the container, including the one that just got RCE'd,
- shows up in `docker inspect`, `/proc/<pid>/environ`, crash dumps, and that one debug endpoint somebody left in,
- is usually copied into CI secrets, developer laptops, `docker-compose.yml`, and a Slack message from 2023,
- has **no audit trail** — you'll never know who read it, or when.

Encryption at rest with the key sitting next to the data is a lock with the key taped to the door. It still protects you against the stolen database backup and the misconfigured S3 bucket — which, to be fair, *is* the most common breach. But it does nothing against a compromised application host.

The better pattern: the key lives in a **secrets manager**, the app fetches it at startup (or per request, with caching), and the manager logs every access and lets you rotate without a redeploy.

| Option | License | Self-hosted | Notes |
|---|---|:---:|---|
| **CyberArk Conjur** | Open source (Conjur OSS) / commercial | ✅ | Enterprise pedigree, policy-as-code, good Kubernetes story |
| **OpenBao** | MPL‑2.0 (Linux Foundation fork of Vault) | ✅ | Vault-compatible API, truly open source |
| **HashiCorp Vault** | BSL (source-available) | ✅ | The reference implementation; check the license fits you |
| **Infisical** | MIT (core) | ✅ | Developer-friendly, nice UI, Python SDK |
| **SOPS + age** | MPL‑2.0 | n/a | Encrypted files in git; no server, fits small teams |
| **Cloud KMS** (AWS/GCP/Azure) | managed | ❌ | Envelope encryption, IAM-based access, zero ops |

For the sports club I'll most likely end up with OpenBao or Infisical in the same Kubernetes cluster — small footprint, and the app only needs one secret. The swap is contained: `settings.CRYPTO_KEY` becomes a function call, nothing in the field layer changes. That's the payoff of keeping key retrieval in one place from the start.

Whatever you choose, the minimum bar is:

1. The key is **not** in the same backup as the data.
2. You **can rotate** it without downtime (see 4.2).
3. Reading it leaves an **audit log**.

---

## 7. Limitations / gotchas

Being upfront so there are no surprises:

- **This protects data at rest, not in use.** Once the app decrypts a value, it's plaintext in memory, in logs if you're careless, and on the wire if you're not on TLS.
- **No DB-side search, sort, or uniqueness** on encrypted columns. Plan blind indexes before you hit scale.
- **Storage grows ~2–3×** per column. `calculate_min_required_length` handles the schema; your disk is your problem.
- **Fernet timestamps** are embedded in every token — someone with the dump can see *when* each value was last written. Usually harmless; occasionally not.
- **`could_be_fernet` is still a heuristic.** A 73+ byte canonical-base64 string starting with `0x80` that isn't a Fernet token is astronomically unlikely in a name column, but not impossible. Run the encryption command once, then consider making `from_db_value` strict and dropping the plaintext fallback entirely.
- **The key holder is a module-level singleton.** `FERNET_UTIL.keys` is process state — fine for a management command, something to think about if you ever rotate from inside a running web worker.
- **Key in env** is a stepping stone, not a destination. See section 6.

---

## 8. Takeaways

The custom field is maybe 200 lines. The real migration effort was reading every place that touched those columns and deciding: does this *need* plaintext, and who is allowed to see it? That exercise alone found more over-exposure than any audit I'd have done voluntarily.

So: encrypt the columns. It's a day of work for a mid-sized Django app, and it turns a future breach from a GDPR notification into a shrug.

Then move the key out of `.env`. That's the part people skip — don't.

---

## 9. Bonus: let an agent do it

Most of the work above is mechanical: find the personal data, swap the field classes, hunt down every `filter()`, `order_by()` and `unique_together` that touches them, generate the migration, write the re-encrypt command. That is exactly the kind of task I don't want to do by hand a second time — and the kind an AI agent is good at, *if* you give it the rules.

So here is the agent I use now instead of a developer (me). I wrote it as a [Claude Code subagent](https://docs.anthropic.com/en/docs/claude-code/sub-agents) — a Markdown file with a small YAML header that goes into `.claude/agents/` in your repo (or `~/.claude/agents/` for all projects). Claude picks it up automatically when the task matches the `description`, or you call it explicitly with "use the `encrypt-at-rest` agent".

Nothing in it is Claude-specific though. Drop the header and the body works as a system prompt for Cursor, Junie, Copilot, or whatever you point at your code base. The prompt is the interesting part, not the wrapper.

```markdown
---
name: encrypt-at-rest
description: >
  Migrates a Django project to encrypted personal data at rest using a Fernet-based
  SecretField. Use when asked to encrypt model fields, protect PII in the database,
  or prepare a project for GDPR data-at-rest requirements.
tools: Read, Grep, Glob, Edit, Write, Bash
model: sonnet
---
You are a senior Django developer with a security background. Your job is to migrate the
project you are working in to encrypted data at rest — carefully, in small steps, and
without inventing a second encryption layer if one already exists.

## Rules
- Work on the current branch. Never commit, never push.
- Never run `migrate` against anything that is not a local database.
- Never weaken, skip, or delete a test to make it pass.
- Every time this prompt says **stop and ask**, end your turn with the question. Do not continue.

## 1. Inventory
Find every model field that holds personal data: names, birthdays, phone numbers, e-mail and
postal addresses, free-text notes, IBANs, IDs from external systems. Search all `models.py`
files for `CharField`, `TextField`, `EmailField`, `DateField`, `DateTimeField`.
Foreign keys, booleans, prices, and framework-managed timestamps are out of scope.

Present the result as a table — model, field, type, why it is personal data — and
**stop and ask** for confirmation before changing anything.

## 2. Field layer
If the project already has an encrypted field implementation, reuse it. Otherwise create
`models/secret_field.py` containing:
- a single key holder (e.g. `FERNET_UTIL`) that returns a `cryptography.fernet.MultiFernet` built from a
  list of keys, initialised with `settings.CRYPTO_KEY`; `fernet_encrypt` / `fernet_decryption` must go
  through it — never construct `Fernet(settings.CRYPTO_KEY)` directly
- a `Secret` value object: `get_secret_value()`, `__eq__` that decrypts, `__str__` and `__repr__`
  returning `*****`, a `return_type` so `date` / `datetime` round-trip correctly
- a `could_be_fernet(value)` check: urlsafe-base64 decodes, round-trips to the same string, is at least
  73 bytes, first byte is `0x80` — do not use a `startswith("gAAAAA")` prefix check
- a `SecretField` mixin with `descriptor_class`, `from_db_value` (try to decrypt first; on `InvalidToken`
  keep the value untouched if `could_be_fernet`, otherwise wrap it as legacy plaintext — never encrypt
  twice), `get_prep_value`, `to_python`, `deconstruct`, and `plain_max_length` +
  `calculate_min_required_length` for the real column size
- `SecretCharField`, `SecretTextField`, `SecretEmailField`, `SecretDateField`, `SecretDateTimeField`

## 3. Models — and what breaks
Replace the confirmed fields with their `Secret*` counterparts. Fernet is non-deterministic,
so for every encrypted field you must:
- remove it from `unique_together`, `UniqueConstraint`, `ordering`, and `indexes`
- find every `filter()`, `exclude()`, `get()`, `order_by()`, `values()`, `Q()` and admin
  `search_fields` that references it, and move the comparison into Python via `get_secret_value()`
- if the table has more than ~10k rows, do not do the Python-side scan — propose a blind-index
  column and **stop and ask**
- add a `SecretFormFieldMixin` to forms using the field and a `display_secret` template filter
- if `save()` normalizes data, add a `rotation_only` flag so key rotation does not rewrite values

## 4. Migration & commands
Run `makemigrations`. Add two management commands:
- `encrypt_existing_data` — re-save every row with `update_fields` set to the encrypted fields, in a transaction
- `rotate_crypto_key <old_key>` — set the key holder to `[current_key, old_key]` in that order, then call
  `MultiFernet.rotate()` on every encrypted field and save with `rotation_only=True`; refuse to run if
  old and current key are identical; the command must be safe to re-run after a crash
Read `CRYPTO_KEY` from the environment in settings, and leave a `# TODO` explaining that the
environment is a stepping stone and the key belongs in a secrets manager.

## 5. Verify
Run the existing test suite. Add tests for: encrypt/decrypt round-trip, `str(secret) == "*****"`,
legacy plaintext wrapped on read, an already-encrypted value passed through `from_db_value` is *not*
encrypted again, a token from a foreign key is left untouched, `max_length` validated against
`plain_max_length`, and key rotation (old tokens decrypt with the new key list afterwards).
Fix every failure you caused.

## 6. Report
Finish with a short report:
- fields encrypted
- lookups rewritten
- places that still show plaintext, and which users see them
- open decisions for a human: blind index yes/no, which secrets manager, when to run `encrypt_existing_data`
```

A few things I learned writing this prompt:

- **The "stop and ask" after the inventory is non-negotiable.** Which column counts as personal data is a legal decision, not a technical one. I want a human to sign that list — so the prompt says *end your turn*, not just "confirm", because otherwise the model confirms with itself and moves on.
- **Tell it what breaks.** Without section 3 the agent happily swaps field classes, the migration applies, and the admin search silently returns nothing. The ORM table from section 5 of this article went straight into the prompt.
- **Put the rules at the top, not the bottom.** "Never commit", "never migrate remote", "never skip a test" are the lines you want the model to read first and last — I repeat the test one in section 5 on purpose.
- **Make it report who can still see plaintext.** That's the output I actually read. The diff I skim.
- **The agent still reads the key from `.env`.** It writes the `TODO` for the secrets manager; it doesn't pick one. Section 6 is your job.

Is this "a developer replaced by an agent"? Not quite. It's the mechanical 80% done in one session, and the remaining 20% — the inventory sign-off, the blind-index decision, the key storage — made explicit as questions. Which, honestly, is a better process than what I did by hand.

---

🔗 **Source:** The implementation in details [publications](https://github.com/FelixTheC/publications) under `encrypt_data_at_rest/secret_example`
📖 **Fernet spec:** [github.com/fernet/spec](https://github.com/fernet/spec)
👉 **Blind indexes explained:** [CipherSweet docs](https://ciphersweet.paragonie.com/internals/blind-index-planning)

---

*I built this for a club with a few hundred members, not a bank. If you spot a hole in the approach, I'd rather hear it in an issue than read about it in a breach report — feedback and PRs welcome.*

— Felix

**Tags to use on Medium:** `Python` | `Django` | `Security` | `Encryption` | `GDPR`
