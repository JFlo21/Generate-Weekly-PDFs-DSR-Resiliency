# Daily Code Review & Code Quality Check — 2026-12-06

Repo: `Generate-Weekly-PDFs-DSR-Resiliency` · Branch: `claude/zealous-ramanujan-8p92bq`

## 1. Executive Summary

No production **code** changed since the Dec 2 initial import — every commit since
(incl. today's `ba50fbc`) is an automated Docusaurus runbook docs update. So this run
is a standing review of the current code, with the requested emphasis on the portal-v2
authentication flow.

The Python billing engine and the Supabase RLS layer are in good shape — RBAC is
correctly enforced server-side (self role-promotion is blocked by RLS; last-admin
demotion is blocked by a DB trigger as well as the UI). No secrets are committed.

The one real problem is in the **front-end session wiring** (`portal-v2`): the login
path *recreates* the Supabase client but leaves the auth-state subscription attached to
the old client, so the React auth context is unlikely to ever observe the new session in
the same tab. If confirmed, sign-in silently bounces back to `/login`. A second, related
defect can hang a legitimately-signed-in user on an infinite loading skeleton. Neither
is covered by a test.

## 2. Top Findings

### [HIGH — Needs verification] Login swaps the Supabase client but not the auth listener
**File:** `portal-v2/src/lib/supabase.ts:36-38`, `portal-v2/src/hooks/useAuth.ts:47-78,88`

**Problem.** `useAuthState` subscribes to `supabase.auth.onAuthStateChange(...)` once on
mount (useEffect `[]`) against client **A** (created at module load with `localStorage`).
`login()` then calls `setSessionStorage(!rememberMe)`, which **constructs a brand-new
client B** (`createSupabaseClient(sessionStorage|localStorage)`) and reassigns the
exported singleton. `signInWithPassword` runs on B, so B emits `SIGNED_IN` to *B's*
listeners — but nothing is subscribed to B. Client A's listener never fires, so
`setSession`/`setUser` never update. `LoginPage` then `navigate('/dashboard')`; `AuthGuard`
reads `user === null` and redirects back to `/login`. Net effect: valid credentials appear
to do nothing.

Compounding it: with "Remember me" unchecked (the default), the session is written to
`sessionStorage`, but on any page reload the singleton is re-created with the
`localStorage` default (`supabase.ts:29-30`), so `getSession()` can't recover it either.

**Why it matters.** This is the primary login path for the whole portal. If it behaves as
the code reads, interactive sign-in is broken in-tab; it's exactly the kind of defect a
unit-test-only suite misses (all tests mock `supabase`). Flagged *Needs verification*
because I could not run the app in this session — but there is no compensating
re-subscription anywhere in the tree (`AuthProvider` sits above `Routes` and never
remounts).

**Recommended fix.** Don't recreate the client. Keep one client and give it a storage
adapter that routes based on a flag set before `signInWithPassword`:

```ts
// supabase.ts
const SESSION_MODE_KEY = 'sb-use-session';
// Initialize FROM storage so a reload restores the choice. sessionStorage
// survives same-tab reloads but is cleared on browser restart — exactly the
// "Remember me unchecked" semantic — so probing it is the source of truth.
let useSessionStore = sessionStorage.getItem(SESSION_MODE_KEY) === '1';
export function setSessionStorage(v: boolean) {
  useSessionStore = v;
  if (v) sessionStorage.setItem(SESSION_MODE_KEY, '1');
  else sessionStorage.removeItem(SESSION_MODE_KEY);
}
const routedStorage: Pick<Storage, 'getItem'|'setItem'|'removeItem'> = {
  getItem:    (k) => (useSessionStore ? sessionStorage : localStorage).getItem(k),
  setItem:    (k, v) => (useSessionStore ? sessionStorage : localStorage).setItem(k, v),
  removeItem: (k) => (useSessionStore ? sessionStorage : localStorage).removeItem(k),
};
export const supabase = createClient(url, anon, {
  auth: { storage: routedStorage, persistSession: true, autoRefreshToken: true },
});
```
Set the flag before sign-in and keep it stable for the tab's lifetime so get/set stay on
the same backend. Because the flag is **persisted in and re-read from `sessionStorage`**,
a reload restores the correct backend — a "Remember me" unchecked session (held in
`sessionStorage`) survives in-tab reloads and is dropped only on tab/browser close, which
is the intended semantic. The single client — and its one `onAuthStateChange` subscription
— never changes identity, so the context updates correctly. (If recreating the client is
kept for some reason, you must tear down and re-register the subscription + re-run
`getSession()` inside `setSessionStorage`.)

### [MEDIUM] A failed profile fetch hangs the user on the loading skeleton forever
**File:** `portal-v2/src/hooks/useAuth.ts:29-45`, `portal-v2/src/components/auth/AuthGuard.tsx:22`

**Problem.** `AuthGuard` computes `resolving = loading || (Boolean(user) && !profile)`.
The comment assumes `user && !profile` always means "fetch in flight." But `fetchProfile`
returns early and leaves `profile === null` whenever the query errors (RLS hiccup, network
blip, transient 5xx). After that, `loading` is already `false` and `profile` never gets
set, so `resolving` stays `true` permanently → the dashboard skeleton renders forever with
no error and no retry.

**Why it matters.** Converts a transient backend error into a hard, unrecoverable "stuck
loading" state for an authenticated user.

**Recommended fix.** Track a terminal profile-fetch state. e.g. add
`profileLoaded: boolean` set to `true` in both the success *and* error branches of
`fetchProfile`, and base `resolving` on it:
`const resolving = loading || (Boolean(user) && !profileLoaded);`
On error, render a retry/error surface rather than the skeleton.

### [LOW] Leftover `[v0]` log prefix and internal addresses in a tracked env file
- `portal-v2/src/hooks/useAuth.ts:41` — `console.warn('[v0] Profile fetch…')` is scaffold
  residue from v0.dev; drop the prefix or route through the app logger.
- `.env.email-config` (tracked, not `.example`) contains internal addresses
  (`admin@linetecservices.com`, `it@linetecservices.com`). No secret, but config like this
  belongs in a `.example` with placeholders. SMTP creds are correctly left commented out.

## 3. Code Quality Improvements

- **`useAuth.ts`** — `login`/`signup`/`resetPassword` are redefined on every render
  (not memoized), so the context `value` is a new object each render; every `useAuth()`
  consumer re-renders on any auth state change. Wrap the handlers in `useCallback` and the
  returned object in `useMemo`.
- **`fetchProfile`** ignores the returned promise in `useEffect`/`onAuthStateChange`
  (fire-and-forget). Acceptable, but note the failure is **not** a promise rejection:
  `maybeSingle()` resolves with `{ data: null, error }`, and the early `return` on `error`
  leaves `profile` unset without recording that the fetch finished — that is what enables
  the MEDIUM hang above. Make the terminal-state handling explicit.
- **`UsersPage.tsx:158`** — `u.email[0].toUpperCase()` will throw on an empty-string email.
  `email` is `NOT NULL` in schema but not guaranteed non-empty; guard with `u.email?.[0] ?? '?'`.
- **`UsersPage.tsx:49-57`** — the `loadUsers` `.then()` has no `.catch()`; a thrown
  (non-PostgREST) error is unhandled. Add a rejection branch that sets `error`.
- **Naming/consistency** — `setSessionStorage(useSession: boolean)` is really
  "set remember-me mode"; the inverted boolean (`setSessionStorage(!rememberMe)`) at the
  call site is a readability trap. Rename to `setPersistence('session'|'local')`.

## 4. Security Review

**Good (no action needed):**
- **RLS is correctly scoped** (`supabase/portal_schema.sql`): `profiles_self_read` is
  SELECT-only on own row; there is **no** self-UPDATE policy, so a non-admin cannot promote
  themselves — role writes require `current_user_role() = 'admin'` (`WITH CHECK` enforced).
  Privilege escalation via the anon key is blocked at the DB.
- **Last-admin demotion** is defended in depth: UI guard (`canDemote`) *and* a
  `BEFORE UPDATE` trigger (`prevent_last_admin_demotion`).
- **Recursion-safe** `current_user_role()` (`SECURITY DEFINER`) avoids the classic
  self-referential-policy infinite recursion.
- **Password-reset enumeration** is handled correctly — `ForgotPasswordPage` shows a
  generic message and never reveals whether the email exists.
- **CAPTCHA** on login/signup/reset; `AuthGuard` guards the dashboard; `RoleGuard` guards
  `/admin/users`. Token storage is Supabase-managed (not hand-rolled cookies).
- No secrets committed; all tokens come from env / GH Actions `secrets.*`.

**To verify / watch:**
- Confirm the **storage bucket** `excel-artifacts` is private and that
  `storage_artifacts_role_select` is the only grant (schema looks correct — verify in the
  live project that no public policy coexists).
- `AuthGuard`/`RoleGuard` are client-side UX only; the real boundary is RLS (which is
  sound). Keep it that way — never move authorization decisions into the client alone.

## 5. Testing Gaps

- **No test for the login/storage-swap path** (`useAuthState.login` + `setSessionStorage`).
  This is the exact area of the HIGH finding. Add a test that asserts the auth context's
  `user` becomes non-null after a mocked successful `signInWithPassword`, *including* the
  storage-swap, so a future regression here fails CI.
- **No test for the profile-fetch-error path** → would catch the MEDIUM infinite-skeleton
  hang. Mock the `profiles` query so `maybeSingle()` **resolves with `{ data: null, error }`**
  (the real failure mode — it does not reject the promise) and assert `AuthGuard` eventually
  leaves `resolving`. A rejection-only test would miss the documented failure.
- `AuthGuard.test.tsx` exists but (per the pattern) exercises the happy path / pending
  redirect; add the error and "user set, profile errored" cases.
- No coverage of the rememberMe=false → reload persistence behavior.

## 6. Suggested Next Actions

1. **Verify then fix the client-swap login bug** — run the app locally (or add the login
   integration test) and apply the single-client routed-storage fix. Highest priority.
2. **Fix the infinite-skeleton hang** by tracking a terminal `profileLoaded` state and
   rendering an error/retry surface on profile-fetch failure.
3. **Add the two missing auth tests** (successful-login state propagation;
   profile-fetch-error recovery) so both fixes are regression-locked.
4. Memoize the auth context handlers/value (`useCallback`/`useMemo`).
5. Guard `UsersPage` against empty email (`u.email?.[0]`) and add a `.catch` to `loadUsers`.
6. Move `.env.email-config` to `.env.email-config.example` with placeholder addresses.
7. Rename `setSessionStorage`→`setPersistence` and drop the `[v0]` log prefix.

## Daily Verdict

**Needs review before merge.**

There is no new diff to merge today, so nothing is blocked right now — but the current
portal-v2 auth code carries a HIGH-severity, test-uncovered defect (client-swap orphans
the auth listener) that, if confirmed, breaks interactive login, plus a MEDIUM defect that
can hang authenticated users. Both must be verified and fixed — and locked with tests —
before the next portal release ships. The Python/Supabase/RLS layers themselves are safe.
