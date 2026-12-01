import { useState, type FormEvent } from 'react'
import { useAppInfo, useLogin, usePersonas, useSwitchPersona } from '@/auth'
import { ROLE_LABEL } from '@/lib/format'

/** Development only: one click signs in as a seeded persona, with no password (audited). */
function DemoPersonas() {
  const personas = usePersonas(true)
  const switchPersona = useSwitchPersona()
  return (
    <section aria-labelledby="demo-personas" className="mt-6 rounded-lg bg-slate-50 p-3 text-sm">
      <h2 id="demo-personas" className="text-xs font-medium text-slate-600">Demo personas (development only)</h2>
      {personas.isPending ? (
        <p role="status" className="mt-2 text-xs text-slate-500">Loading demo personas…</p>
      ) : personas.isError ? (
        <div role="alert" className="mt-2 text-xs text-rose-700">
          Couldn't load the demo personas.{' '}
          <button type="button" className="underline" onClick={() => void personas.refetch()}>Try again</button>
        </div>
      ) : personas.data.length === 0 ? (
        <p className="mt-2 text-xs text-slate-500">No demo personas yet. Seed the database first.</p>
      ) : (
        <ul className="mt-2 space-y-1.5">
          {personas.data.map((p) => (
            <li key={p.id}>
              <button
                type="button"
                disabled={switchPersona.isPending}
                onClick={() => switchPersona.mutate(p.id)}
                className="w-full rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-left hover:bg-slate-100 disabled:opacity-60"
              >
                Sign in as {p.full_name} ({ROLE_LABEL[p.role]})
              </button>
            </li>
          ))}
        </ul>
      )}
      {switchPersona.isError && (
        <p role="alert" className="mt-2 text-xs text-rose-700">{switchPersona.error.message}</p>
      )}
      <p className="mt-3 text-xs text-slate-500">
        Or use the form: rm@demo.local, rm2@demo.local, credit@demo.local or compliance@demo.local, password from
        SEED_PASSWORD (default demo1234).
      </p>
    </section>
  )
}

export function LoginPage() {
  const info = useAppInfo()
  const login = useLogin()
  const [email, setEmail] = useState('rm@demo.local')
  const [password, setPassword] = useState('')

  function submit(e: FormEvent) {
    e.preventDefault()
    login.mutate({ email, password })
  }

  return (
    <div className="grid min-h-svh place-items-center bg-brand-900 px-4">
      <div className="w-full max-w-sm rounded-2xl bg-white p-8 shadow-xl">
        <h1 className="text-xl font-semibold">Open MSME CRM</h1>
        <p className="mt-1 text-sm text-slate-500">Sign in to your portfolio.</p>

        <form onSubmit={submit} className="mt-6 space-y-4">
          <div>
            <label htmlFor="email" className="text-sm font-medium">
              Email
            </label>
            <input
              id="email"
              type="text"
              autoComplete="username"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              required
            />
          </div>
          <div>
            <label htmlFor="password" className="text-sm font-medium">
              Password
            </label>
            <input
              id="password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
              required
            />
          </div>
          {login.isError && (
            <p role="alert" className="text-sm text-rose-700">
              {login.error.message}
            </p>
          )}
          <button
            type="submit"
            disabled={login.isPending}
            className="w-full rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-60"
          >
            {login.isPending ? 'Signing in…' : 'Sign in'}
          </button>
        </form>

        {info.data?.dev_persona_switch && <DemoPersonas />}
      </div>
    </div>
  )
}
