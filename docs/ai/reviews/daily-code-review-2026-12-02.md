# Daily Code Review & Code Quality Check — 2026-12-02

**Repo:** `generate-weekly-pdfs-dsr-resiliency` · **Branch:** `claude/zealous-ramanujan-aufu7v` (even with `master`)
**Reviewer:** automated senior-engineer pass
**Scope:** changed code since the last review (only `#458`), then a focused re-read of the `portal-v2/` authentication flow per the task's special-focus areas.

---

## 1. Executive Summary

**No application code shipped in the daily window.** The only substantive commit since the
2026-11-26 review is `8c539b5` (`fix(deps): cap sentry-sdk below 3`, **#458**, 2026-11-29); every
other commit is an automated `docs(runbook)` update from the Notion Worker. `#458` is a clean,
well-scoped hotfix — it caps `sentry-sdk>=2.54.0,<3`, adds `tests/test_sentry_sdk_pin.py` (which
fails if the ceiling is dropped *or* if the installed SDK loses `start_transaction` /
`ThreadingIntegration(propagate_hub=...)`), documents the outage root cause in the ledger, and
touches **no** pipeline code. Nothing to change there.

With no new feature code, this run re-read the portal auth flow in depth and surfaced two distinct,
previously-conflated auth issues (§2). The `setSessionStorage()` "Remember me" implementation
**recreates the entire Supabase client on every login**, orphaning the `onAuthStateChange`
subscription registered at mount — but, verified against the pinned `@supabase/auth-js@2.98.0`
source, this is **masked in practice** by GoTrue's `BroadcastChannel` (keyed on the shared
`storageKey`), which still delivers `SIGNED_IN` to the discarded client's listener in any browser
with BroadcastChannel. So within-session login works; the client-recreation is a **fragility** (it
relies on that crutch and breaks only where BroadcastChannel is absent/disabled), not the headline
break I first took it for — it is downgraded accordingly. The genuinely user-visible carry-over bug
is **separate**: on a same-tab reload with "Remember me" OFF, the token lives in `sessionStorage`
but the module re-initializes against `localStorage`, so the session is dropped — a storage-choice
bug independent of the listener. Both are fixed by the single-client + storage-probe adapter in §2.

The confirmed **last-admin `DELETE` lockout** (Medium) and **weak password floor** (Medium) from
the 2026-11-26 review remain open (both are Supabase-side, outside this branch). The daily-review
PR backlog has grown again — see §6.

**Overall health: good.** Billing pipeline unchanged and sound; `#458` is solid. The portal auth
finding is a real bug to fix but does not threaten the billing cron.

---

## 2. Top Findings

### [Low] `setSessionStorage()` recreates the Supabase client and orphans the auth-state listener (masked by BroadcastChannel)
- **Where:** `portal-v2/src/lib/supabase.ts:36-38`, `portal-v2/src/hooks/useAuth.ts:47-78, 88`.
- **Problem:** `setSessionStorage()` does `supabase = createSupabaseClient(...)` — a brand-new
  `createClient` instance — and `login()` calls it *before every* `signInWithPassword` (line 88).
  The auth provider subscribed `supabase.auth.onAuthStateChange(...)` **once at mount**
  (`useAuth.ts:65`, `useEffect` deps `[]`) on the *original* client, so after the swap the new
  client's `SIGNED_IN` fires on a different `GoTrueClient`'s `stateChangeEmitters` than the one the
  listener is bound to.
- **Why it is Low, not High (verified):** I checked the pinned `@supabase/auth-js@2.98.0` source.
  The `GoTrueClient` constructor creates `new BroadcastChannel(this.storageKey)` whenever
  `isBrowser() && globalThis.BroadcastChannel && persistSession && storageKey` — and the channel name
  is the `storageKey` **string**, which is identical whether the client is backed by `localStorage`
  or `sessionStorage`. `_notifyAllSubscribers('SIGNED_IN', session)` defaults `broadcast=true` and
  `postMessage`s on that channel; the receiving client's handler calls
  `_notifyAllSubscribers(..., false)`, invoking **its own** `onAuthStateChange` subscribers. So the
  mount-time listener on the discarded client *does* get `SIGNED_IN`, and within-session login works
  in every browser with BroadcastChannel (Chrome/Edge/Firefox, Safari ≥15.4). The orphaning only
  bites where BroadcastChannel is unavailable or threw in the constructor's try/catch, or if
  `persistSession` were false. It is therefore a **fragility** — the code works only because of an
  undocumented cross-client crutch — not the user-visible break. (The genuinely user-visible
  "Remember me"-off refresh logout the last two reviews flagged is a *separate* bug — the next
  finding — because a reload is a fresh module init where BroadcastChannel plays no part.)
- **Recommended fix:** Still worth doing — remove the fragility and fix the reload bug in one move.
  Create the client **once** with a thin storage adapter that delegates to a swappable backend, flip
  the backend on the "Remember me" choice, and derive the initial backend from where a session
  actually lives so a reload restores the storage choice:
  The sketch below is **illustrative, not drop-in** — it must be slotted into the existing module's
  `isSupabaseConfigured` guard and reuse its `supabaseUrl`/`supabaseAnonKey` bindings; it only shows
  the adapter mechanics:
  ```ts
  // supabase.ts — only reached when isSupabaseConfigured (keep the existing guard;
  // supabaseUrl / supabaseAnonKey are the module's existing, validated bindings).
  // GoTrue persists under `sb-<project-ref>-auth-token`; derive the ref from the URL host.
  const AUTH_KEY = `sb-${new URL(supabaseUrl).hostname.split('.')[0]}-auth-token`;

  // Restore the storage CHOICE on reload: a tab-scoped session (Remember-me OFF) lives
  // in sessionStorage; otherwise use localStorage. The adapter keeps exactly ONE copy
  // of AUTH_KEY (setItem clears the other store; a mode switch clears the one we leave),
  // so "both populated" shouldn't arise — but prefer localStorage when both somehow hold
  // a key, and let getSession() validate/expire it, rather than blindly trusting session.
  let backend: Storage =
    localStorage.getItem(AUTH_KEY) !== null ? localStorage
    : sessionStorage.getItem(AUTH_KEY) !== null ? sessionStorage
    : localStorage;
  const other = (): Storage => (backend === sessionStorage ? localStorage : sessionStorage);

  const storageAdapter: Storage = {
    get length() { return backend.length; },
    key: (i) => backend.key(i),
    getItem: (k) => backend.getItem(k),
    // Scope cleanup to the auth key only — never the global clear(), which would wipe
    // unrelated portal/integration keys. setItem drops the other store's copy so exactly
    // one token exists; removeItem (what signOut calls) clears the key from BOTH stores.
    setItem: (k, v) => { other().removeItem(k); backend.setItem(k, v); },
    removeItem: (k) => { localStorage.removeItem(k); sessionStorage.removeItem(k); },
    clear: () => { backend.clear(); },           // delegate; do NOT clear both globally
  } as Storage;

  export const supabase = createClient(supabaseUrl, supabaseAnonKey, {
    auth: { storage: storageAdapter, persistSession: true, autoRefreshToken: true },
  });

  // Flip backend BEFORE signInWithPassword; drop the token from the store we're leaving.
  export function setSessionStorage(useSession: boolean) {
    const next = useSession ? sessionStorage : localStorage;
    if (next !== backend) backend.removeItem(AUTH_KEY);
    backend = next;
  }
  ```
  **Four things this fix must get right together** (per PR review feedback): (1) keep one client, so
  the `onAuthStateChange` listener survives; (2) derive the initial `backend` from where a session
  actually lives so a Remember-me-OFF session in `sessionStorage` survives same-tab reload; (3) scope
  all cleanup to `AUTH_KEY` across both stores (never a global `clear()`, which would destroy
  unrelated keys) so `signOut()`/a mode switch can't leave a stale token a later reload resumes; and
  (4) don't blindly trust a `sessionStorage` key over a `localStorage` one — prefer the persistent
  store when both exist and let `getSession()` validate/expire the chosen token. Keep this inside the
  existing `isSupabaseConfigured` guard so a missing `VITE_SUPABASE_URL` still renders `ConfigError`
  instead of throwing at module load.

  If recreating the client must stay instead, the provider must re-subscribe after each swap (expose a
  "client changed" signal and re-run the `onAuthStateChange` effect) — but the adapter is cleaner.

### [Medium] Same-tab reload with "Remember me" OFF drops the session (the real carry-over refresh-logout)
- **Where:** `portal-v2/src/lib/supabase.ts:29-31` (module init), `useAuth.ts:55` (`getSession` at mount).
- **Problem:** With "Remember me" OFF, login swaps the client to `sessionStorage`, so the token is
  persisted there. On a same-tab **reload**, the module re-initializes `supabase` against the default
  `localStorage` (`supabase.ts:29-31`) and the provider's one-time `getSession()` reads `localStorage`
  — which has no token — so the user is logged out even though a valid session still sits in
  `sessionStorage` for that tab. This is the "Remember me"-off refresh-logout the 2026-10-20 and
  2026-11-26 reviews reported but did not root-cause. Unlike Finding 1 it is **not** masked by
  BroadcastChannel: a reload is a fresh page load with no other client to broadcast from.
- **Why it matters:** Availability/UX on the auth flow — a deliberate "don't remember me" choice
  turns an ordinary refresh into an unexpected logout.
- **Recommended fix:** The same single-client + storage-probe adapter in Finding 1: derive the initial
  `backend` from where a session actually lives (`sessionStorage.getItem(AUTH_KEY) !== null ?
  sessionStorage : localStorage`) so the reload restores the storage choice. Covered by the same
  same-tab reload test called for in §5.

### [Medium] A failed profile fetch strands the user on an infinite loading skeleton
- **Where:** `portal-v2/src/hooks/useAuth.ts:29-45` (`fetchProfile`), `AuthGuard.tsx:22`.
- **Problem:** `fetchProfile` logs and `return`s on error, leaving `profile = null`. `AuthGuard`
  computes `resolving = loading || (Boolean(user) && !profile)` (line 22) on the assumption that a
  logged-in user *always* has a profile row, so `user && !profile` means "fetch in flight." But if
  the `profiles` select fails transiently (network blip, RLS edge, PostgREST hiccup), `profile`
  stays `null` **permanently** — `resolving` never clears, and the user is stuck on the skeleton
  with no retry and no error surface.
- **Why it matters:** Availability. A recoverable backend blip becomes a hard, silent hang on the
  single gate every authenticated page passes through.
- **Recommended fix:** Track profile-load outcome explicitly, e.g. a `profileState:
  'loading' | 'loaded' | 'error'`, and have `AuthGuard` stop resolving on `'error'` — show a retry
  affordance or route to a lightweight error page rather than an eternal skeleton. A bounded
  timeout/retry is only a complement, not a substitute: it must **terminate into the `'error'`
  state** when the retries are exhausted, or a failure that outlasts them leaves `profile = null`
  and the skeleton hangs exactly as before (per PR review feedback). The terminal state is the fix;
  the retry only shrinks how often it's reached.

### [Low · carry-over, still open] Supabase-side auth gaps from the 2026-11-26 review
- **Where:** Supabase project `poeyztlmsawfoqlanucc` (not this branch).
- **Problem:** (a) **Last-admin `DELETE` lockout** — a sole admin can delete their own `profiles`
  row and lock everyone out; there is a `BEFORE UPDATE` demotion guard but no `DELETE` guard.
  (b) **Weak password floor** — policy sits at Supabase's default minimum of 6 with no
  leaked-password protection. (c) Stray `EXECUTE` grants on `SECURITY DEFINER` trigger functions.
- **Why it matters:** (a) is a genuine self-inflicted-lockout risk; (b) is weak for a billing/admin
  portal. Both were confirmed/examined last run and remain unaddressed.
- **Recommended fix:** Add a `BEFORE DELETE` trigger (or DELETE-deny RLS) mirroring
  `prevent_last_admin_demotion`; raise the Supabase minimum password length to ≥8 and enable
  leaked-password protection; `REVOKE EXECUTE ... FROM PUBLIC, anon, authenticated` on the trigger
  functions. (Full SQL in the 2026-11-26 review.) **Raise the client validators in lockstep** (per
  PR review feedback): if only the server floor moves to 8, the sign-up and reset forms still accept
  `minLength={6}` (`LoginPage.tsx:137`, `ResetPasswordPage.tsx:118,148`) and users submit 6–7-char
  passwords only to hit an avoidable backend rejection. Bump those `minLength`s to match the new
  floor — but leave **sign-in** able to accept shorter legacy passwords (or migrate those accounts
  explicitly) so existing users aren't locked out.

---

## 3. Code Quality Improvements

- **Leftover scaffold tag.** `useAuth.ts:41` logs `'[v0] Profile fetch returned an error:'` — the
  `[v0]` prefix is a v0.dev scaffolding artifact. Harmless but it is the only such tag left in the
  auth path; drop it or replace with a real logger namespace.
- **Make the "UX-only" nature of the guards explicit.** `AuthGuard`/`RoleGuard` are client-side and
  bypassable by anyone with the anon key; they are UX, and the real authorization is Supabase RLS
  (verified default-deny + self-read last run). A one-line comment on each guard pointing at the RLS
  policy would stop a future contributor from mistaking them for a security boundary.
- **`setSessionStorage` comment is now misleading.** The comment at `useAuth.ts:86-87` ("Storage is
  captured at createClient time — swap BEFORE signInWithPassword") documents the *reason* the client
  is recreated but not the *cost* (orphaned listener). If the adapter fix lands, delete the comment;
  if not, note the listener caveat there.

---

## 4. Security Review

- **No regressions in the reviewed auth code.** Positives worth recording: the forgot-password flow
  (`ForgotPasswordPage.tsx:23-34`) is **not** vulnerable to email enumeration — it shows the same
  in-place success state regardless of whether the address exists and only surfaces a generic error
  on transport failure. hCaptcha is wired into login, signup, and reset. `ResetPasswordPage`
  correctly handles the PKCE `token_hash` recovery flow with an explicit `verifyOtp` and gates submit
  on `readyToReset`.
- **Token storage (inherent).** Sessions live in `localStorage`/`sessionStorage` (supabase-js
  browser default), so tokens are exfiltratable via any XSS. This is accepted for the SDK but makes a
  strict Content-Security-Policy the primary mitigation — **verify a CSP is actually set on the
  Vercel deployment** (not confirmed this pass).
- **Anon key in bundle is by design** — it is public; RLS is the guard, and RLS was verified
  default-deny last run. No action.
- **Error-message leakage:** `ResetPasswordPage.tsx:66-72` passes raw Supabase error text through to
  the UI for non-expiry errors. Low risk (Supabase messages are generic), but prefer a mapped set of
  user-facing strings over echoing `err.message`.

---

## 5. Testing Gaps

- **The login hook is untested — highest-value gap.** `src/hooks/__tests__/` has no `useAuth` test,
  and `src/lib/__tests__/` has no `supabase.ts` test. The `login`/`signup`/`logout`/`resetPassword`
  flow and the `setSessionStorage` remember-me swap — the single most critical client path — have
  **zero** coverage. Two tests are needed: (a) one that mocks `createClient` and asserts the
  mount-time `onAuthStateChange` handler still receives `SIGNED_IN` after a remember-me swap (catches
  the orphaned-listener half of §2 Finding 1), and (b) a **same-tab reload** test — sign in with
  Remember-me OFF, re-initialize the module, and assert the session is still read from
  `sessionStorage` (catches the storage-choice-not-restored half).
  (`ResetPasswordPage`, `AuthGuard`, `RoleGuard`, `PendingApprovalPage` *do* have component tests.)
- **AuthGuard "profile fetch failed" branch** (Finding 2) is uncovered. Note `fetchProfile` does
  **not** reject on a query failure — it inspects the `{ data, error }` tuple and `return`s on
  `error` (`useAuth.ts:38-42`), so the test must mock `maybeSingle()` **resolving** with
  `{ data: null, error }` (not a rejected promise) and assert the guard stops resolving / surfaces an
  error rather than hanging on the skeleton forever.

---

## 6. Suggested Next Actions

1. **Fix the "Remember me"-off refresh logout** (§2 Finding 2) with the single-client +
   storage-probe adapter, which also removes the client-recreation fragility (§2 Finding 1) and
   adds the same-tab reload + listener-swap regression tests from §5. One change closes the
   user-visible carry-over bug and the fragility together.
2. **Harden the profile-fetch failure path** (§2 Finding 3) so a transient error terminates into an
   error state instead of hanging the skeleton.
3. **Add the last-admin `DELETE` guard and raise the password policy** in Supabase (§2 Finding 4),
   bumping the sign-up/reset client validators in lockstep — small, high-value, already specified.
4. **Verify a CSP is set** on the portal's Vercel deployment (token-storage mitigation).
5. **Drain the daily-review PR backlog.** Open `docs(review)` PRs are accumulating (`#457`, `#446`,
   `#441`, `#432`, `#431`, `#430`, `#429`, `#428`, `#426`, `#422`, plus this one). They never merge
   on their own — close or merge the stale ones so the signal isn't lost in the noise.
6. **Triage the stale security-relevant Dependabot PRs** (e.g. `#427` pillow 13, `#324` pandas 3,
   `#425`/`#424` react 19 for the website) — decide merge-or-close rather than leaving them open.

---

## Daily Verdict

**Safe to merge.** Nothing in the daily window is broken: the only code change (`#458`) is a clean,
well-tested, well-documented hotfix, and the billing pipeline is untouched. The portal auth findings
are all **pre-existing** and confined to the `portal-v2` client — the worst is a Medium "Remember
me"-off refresh logout; the client-recreation issue is only a Low fragility (verified masked by
auth-js's BroadcastChannel), not the break it first appeared to be. None affects the billing cron,
so they belong in the portal backlog as prioritized follow-ups, not as blockers on today's
(nonexistent) pipeline changes.
