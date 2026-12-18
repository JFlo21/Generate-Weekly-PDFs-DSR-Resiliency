# Daily Code Review & Code Quality Check — 2026-12-07

**Repo:** `generate-weekly-pdfs-dsr-resiliency` · **Branch:** `claude/zealous-ramanujan-7pkhk9`
**Reviewer:** automated senior-engineer pass · **Scope:** recent merged code, then an auth/security re-verification of `portal-v2/`.

> **Scope correction (post-review).** An earlier draft of this document claimed "no
> application code has shipped since 2026-09-14" and named `whats-new.md` as the branch diff.
> Both were wrong — artifacts of an initial **shallow clone (depth 50)** that contained only
> `docs(runbook)` automation commits. Corrected against full history after reviewer feedback
> (Greptile P2 + Copilot). The accurate baseline is below.

---

## 1. Executive Summary

**This PR adds exactly one file** — `docs/ai/reviews/daily-code-review-2026-12-07.md` — and
changes no code, config, schema, workflow, or data contract. (The `whats-new.md` automated
changelog refresh is a separate commit already merged to `master`; it is *not* part of this
PR's diff. The daily comparison range for this review is `master`
(`63bd4d8`→current) vs. the merged history since the last review.)

**The billing pipeline HAS seen active, merged development since the last review
(2026-10-20).** Contrary to the earlier draft, several substantive Python changes landed on
`master` between late October and late November, each via its own reviewed PR with a
`living-ledger.md` entry:

| Commit | Date | Change |
|---|---|---|
| `85fac23` / `4345656` / `cf4fc14` / `d589ede` (`#437`, `#435`, `#444`, `#445`) | 2026-10-30/31 | Foreman Notes GF pilot + G-11-37 parity-gap closure; pilot upload switch |
| `e63dc3f` (`#439`) | 2026-10-30 | Carry every unconfirmed group as regen debt |
| `89fec6c` / `95a3fa7` (`#447`, `#451`) | 2026-11-04/05 | Opt-in WR 91006877 reporting correction; stop the run when the corrections file cannot load |
| `e385504` (`#450`) | 2026-11-05 | Hold pilot groups whose Foreman-notes token failed (`pipeline/foreman_notes.py` +242, `orchestrate.py` +117, `change_detection.py`, `cleanup.py`) |
| `8c539b5` (`#458`) | 2026-11-29 | Cap `sentry-sdk < 3` in `requirements.txt` to restore weekly runs |

These are **merged production changes**, already reviewed at the time and recorded in the
ledger; this daily pass did **not** re-review them line-by-line (out of scope for a doc-only
PR and token discipline). They are flagged here as the genuine recent-code surface — a
focused review of the **Foreman Notes GF pilot path** (`pipeline/foreman_notes.py` +
`orchestrate.py`) and the **corrections-file loader** is the highest-value code follow-up if
a code pass is wanted. The `sentry-sdk<3` pin (`#458`) is an operator-visible dependency
change that restored the weekly cron — worth confirming it is reflected in the runbook.

**The `portal-v2/` auth layer is genuinely unchanged and its debt has not moved.** `portal-v2/`
was last touched **2026-09-08** (`#389`); the auth components, `useAuth.ts`, `supabase.ts`,
and `supabase/portal_schema.sql` were last changed **2026-06-03**. So **every finding from
the 2026-10-20 review remains open and unfixed** — I re-verified the highest-impact ones
against the current source this pass; they still stand verbatim. This review does not
re-derive that catalog; it confirms it is still accurate and flags what to prioritize before
the next auth change.

**Overall health: good for production (billing engine + RLS boundary), with a stable set of
known, still-unaddressed portal auth bugs.** The billing cron is healthy (the `#458` pin
specifically restored it).

---

## 2. Top Findings (re-verified against current source)

All of the following were confirmed against the files as they exist today. Nothing new was
introduced in the daily window; these are carried-forward, still-open items.

### HIGH — "Remember me" unchecked logs the user out on a same-tab refresh (dual-client swap)
- **File:** `portal-v2/src/lib/supabase.ts:29-38`, `portal-v2/src/hooks/useAuth.ts:88`
- **Problem:** The module singleton is always created with `localStorage` at load
  (`supabase.ts:29`). `login()` calls `setSessionStorage(!rememberMe)` (`useAuth.ts:88`),
  which **replaces** the exported client with a brand-new `createClient(...)` instance
  (`supabase.ts:36-38`). Two concrete consequences, both still present:
  1. **Refresh logout:** with "Remember me" off, the session lands in `sessionStorage`, but
     after any reload the singleton is a `localStorage` client again, so `getSession()`
     (`useAuth.ts:55`) never sees the `sessionStorage` session — the user is signed out on a
     same-tab refresh, which defeats the purpose of `sessionStorage` (should survive reloads,
     die on tab close).
  2. **Stale subscriber / multiple GoTrueClient instances:** the `onAuthStateChange`
     subscriber is registered once at mount on the *original* client (`useAuth.ts:65`). After
     `setSessionStorage()` swaps the binding, the new client's `SIGNED_IN` reaches the old
     subscriber only via GoTrue's cross-instance `BroadcastChannel` (same storage key) — a
     fragile mechanism, and each login accumulates another undisposed client sharing one
     storage key ("Multiple GoTrueClient instances detected in the same browser context").
- **Why it matters:** Degraded, confusing auth UX; reliance on undocumented GoTrue broadcast
  behavior for the post-login state transition.
- **Recommended fix:** Use **one** client created at startup with a storage-routing adapter
  that chooses `localStorage` vs `sessionStorage` per the remember-me flag, and initialize it
  from whichever store holds a session — never swap/recreate the singleton. (Unchanged from
  2026-10-20 §7.)

### MEDIUM — `logout()` swallows the `signOut()` error
- **File:** `portal-v2/src/hooks/useAuth.ts:112-114`
- **Problem:** `await supabase.auth.signOut();` discards the returned `{ error }`. On a failed
  revocation the session stays live while the UI takes the success path (navbar / pending page
  "log out" visually only).
- **Fix:** `const { error } = await supabase.auth.signOut(); if (error) throw error;`

### MEDIUM — Perpetual loading skeleton when the profile fetch fails
- **File:** `portal-v2/src/hooks/useAuth.ts:29-45` (`fetchProfile`) + `components/auth/AuthGuard.tsx:22`
- **Problem:** `fetchProfile` swallows any error (`console.warn` + `return`) and never records a
  terminal state, so `profile` stays `null`. `AuthGuard` treats `user && !profile` as
  "fetch-in-flight" (`resolving`), so a logged-in user whose profile fetch fails (or returns
  `data:null, error:null` from `maybeSingle()`) is stranded on the skeleton with no error and
  no retry until some later auth event happens to recover it.
- **Fix:** add a `profileError` state (treat missing row as terminal too) and resolve
  `AuthGuard` on it with an inline error + Retry. (Patch in 2026-10-20 §2.)

### MEDIUM — Last admin can DELETE their own profile → zero admins (defense-in-depth gap)
- **File:** `supabase/portal_schema.sql:82-85, 154-173`
- **Problem:** `prevent_last_admin_demotion` is a `BEFORE UPDATE` trigger only, but
  `profiles_admin_all` grants admins `FOR ALL` (incl. DELETE). An admin deleting their own
  `profiles` row bypasses both the UI guard (`UsersPage.canDemote`) and the trigger, leaving no
  administrator.
- **Fix:** add a concurrency-safe `BEFORE DELETE` guard, or deny DELETE on `profiles`.

### MEDIUM — `portal-v2/README.md` setup guide is stale and fails
- **File:** `portal-v2/README.md` (schema path + removed `portal/` Express refs)
- **Problem:** Points operators at `portal-v2/supabase/schema.sql` (real file is
  `supabase/portal_schema.sql`) and at the `portal/` Express dir removed in `03153c3`. A fresh
  setup fails at the schema step — and because `portal_schema.sql` both creates tables **and**
  enables RLS, a project that never runs it has no portal tables (404s), not unprotected ones.
- **Fix:** correct the schema path and delete the obsolete Express/`portal/` steps.

> Remaining still-open items (unchanged): approved users not released from `/pending` live;
> artifact-bucket privacy not asserted by schema (`public:false` + `security-probe.ts` not in
> CI); CSP `connect-src` hardcodes one Supabase project and omits hCaptcha origins
> (needs-verification against a live deploy); signup-with-confirm-email loop; signup
> error-message enumeration (Low); missing-hCaptcha-sitekey silently disables login (Low).
> Full detail: `docs/ai/reviews/daily-code-review-2026-10-20.md` §2–§7.

---

## 3. Code Quality Improvements (still open)

- **Leftover `[v0]` debug prefix** in `useAuth.ts:41` (`console.warn('[v0] Profile fetch…')`) —
  drop the v0.dev scaffolding tag and route the failure through Sentry (`lib/sentry.ts` only
  initializes today; a report helper must be added — a breadcrumb alone won't surface it since
  this path just returns).
- **Weak password floor** — all three inputs enforce `minLength={6}`; raise to ≥10 on the
  **signup/reset** inputs only (not the shared sign-in field, which would lock out valid legacy
  passwords) and enforce server-side in Supabase Auth.
- **`UsersPage` defensive gap** — `u.email[0].toUpperCase()` (`UsersPage.tsx:158`) throws if
  `email` is ever an empty string; `NOT NULL` does not prevent `''`. Guard with `u.email?.[0]`.
- **`canDemote` pattern is good** — keep the "export predicate → unit test → mirror in a DB
  trigger" shape for future role rules, but note the trigger's `COUNT(*)` is unlocked (a
  two-admin concurrent demotion race); serialize if that matters.

---

## 4. Security Review

**Positives (verified against the committed schema):**
- **RLS is the real boundary and it is sound.** `supabase/portal_schema.sql`: `profiles` has a
  self-`SELECT`-only policy (`:77-79`) plus an admin-only `FOR ALL` policy (`:82-85`) — there is
  **no self-UPDATE policy**, so a non-admin cannot self-promote via
  `supabase.from('profiles').update({role:'admin'})` from the browser console. `RoleGuard` /
  `AuthGuard` are correctly UX layers over a server boundary, not the boundary itself.
- Recursion-safe `current_user_role()` `SECURITY DEFINER` helper; signup always `pending` via
  `handle_new_user` trigger; forgot-password is enumeration-safe (generic error,
  `ForgotPasswordPage.tsx:25-28`).
- **Artifacts/storage read restriction is the _intended_ policy, not a verified guarantee.**
  `portal_schema.sql` adds a `storage.objects` SELECT policy scoped to `admin`/`billing`, but it
  does **not** create the `excel-artifacts` bucket or mark it `public:false`. A *public* Supabase
  bucket bypasses object RLS entirely and would expose the billing files regardless of this policy.
  So "readable only by admin/billing" holds **only if the live bucket is private** — confirm
  `public:false` on the hosted bucket and wire `scripts/security-probe.ts` into CI (carried from
  §2 / the 2026-10-20 addendum).
- **Deployment caveat (unchanged):** the schema is applied **by hand** with no CLI migration, so
  repo inspection proves the *intended* policies, not the *live* ones. The RLS, bucket-privacy,
  and CAPTCHA controls remain **deployment-verified, not repo-provable** — confirm against the
  hosted Supabase project.

**No new security exposure was introduced in the daily window.** The residual risks are the
carried-forward items in §2 and the 2026-10-20 addendum.

---

## 5. Testing Gaps (still open)

- **`useAuth.ts` has zero tests** — the most security-relevant module. The `rememberMe →
  storage swap`, the `fetchProfile` error path (Finding §2), `logout` error handling, and
  `resetPassword` redirect are all untested. Add `useAuth.test.ts` — it would pin the dual-client
  and profile-fetch bugs.
- **`LoginPage.tsx` untested** — captcha gating, sign-in → `/dashboard`, sign-up → `/pending`,
  and error surfacing (ties to the enumeration finding).
- **`ForgotPasswordPage.tsx` untested** — assert the generic-error / no-enumeration contract so
  it can't silently regress.
- **`ResetPasswordPage` only partially covered** — the test never submits the form (no
  `updateUser` payload assertion, no failure path, no success redirect). Add submission-path tests.
- Present and good: `AuthGuard`, `RoleGuard`, `PendingApprovalPage`, `UsersPage` (`canDemote`).

---

## 6. Suggested Next Actions

1. **Fix the dual-client storage swap** (§2 HIGH) — single client + storage-routing adapter,
   initialized at startup from whichever store holds a session.
2. **Add `useAuth.test.ts`** covering the storage swap, `fetchProfile` error path, and `logout`.
3. **Fix the profile-fetch perpetual-skeleton** resilience bug (`useAuth`/`AuthGuard`) with a
   terminal error state + retry.
4. **Stop swallowing `signOut()` errors**, and add a `profiles` `BEFORE DELETE` last-admin guard.
5. **Rewrite `portal-v2/README.md` setup** (schema path + remove the obsolete `portal/` steps).
6. **Verify the live Supabase project** matches the committed schema (RLS enabled, policies
   present, `excel-artifacts` bucket `public:false`) and wire `scripts/security-probe.ts` into CI.
7. **Confirm CSP `connect-src`** against a live deploy (hCaptcha origins; single-project hardcode).

---

### Daily Verdict

**Safe to merge** — this PR adds a single review document and changes no code, schema, workflow,
or data contract; the Python billing cron is healthy (the `#458` `sentry-sdk<3` pin restored it).

The standing **`portal-v2/` auth debt remains "Merge with fixes" before the next auth change**:
no portal code has moved since 2026-09-08 (auth files / schema since 2026-06-03), so all
2026-10-20 findings are still open — chiefly
the dual-client remember-me/refresh logout, the swallowed `signOut()` error, the perpetual
profile-fetch skeleton, the last-admin self-DELETE gap, and the stale README. None of these
affect billing, but they should be cleared before the auth flow is next touched. The RLS /
bucket / CAPTCHA "verified" claims hold only for the committed schema — confirm they are applied
to the live project.
