import { act, fireEvent, render, screen } from '@testing-library/react'
import { mockInvoke } from '../../../tests/setup/tauri'
import { CharSearchGeminiSettings } from './CharSearchGeminiSettings'

const FAKE_KEY = 'AIzaFakeKeyForTests_123'

describe('CharSearchGeminiSettings', () => {
  beforeEach(() => {
    mockInvoke('frontend_log', async () => {})
  })

  it('saves the pasted key, checks it right away and never shows it again', async () => {
    const calls: string[] = []
    let saved = false
    mockInvoke('charsearch_gemini_settings', async () => ({ keySaved: saved, tier: 'free' }))
    mockInvoke('charsearch_gemini_save_key', async (args: { key: string }) => {
      calls.push(`save:${args.key === FAKE_KEY}`)
      saved = true
      return { keySaved: true, tier: 'free' }
    })
    mockInvoke('charsearch_gemini_check_key', async () => {
      calls.push('check')
      return { ok: true, code: 'ok', message: 'The key works.' }
    })
    const changed = vi.fn()
    window.addEventListener('charsearch-gemini-changed', changed)

    render(<CharSearchGeminiSettings />)
    expect(await screen.findByText('Not set')).toBeInTheDocument()
    expect(screen.getByText(/Press Create API key/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Check key/ })).toBeDisabled()

    const input = screen.getByLabelText('Gemini key') as HTMLInputElement
    expect(input.type).toBe('password')
    fireEvent.change(input, { target: { value: FAKE_KEY } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
    })

    expect(calls).toEqual(['save:true', 'check'])
    expect(await screen.findByRole('status')).toHaveTextContent('The key works.')
    expect(screen.getByText('Saved')).toBeInTheDocument()
    expect(input.value).toBe('')
    expect(document.body.textContent).not.toContain(FAKE_KEY)
    expect(changed).toHaveBeenCalledTimes(1)
    window.removeEventListener('charsearch-gemini-changed', changed)
  })

  it('says plainly when the saved key does not work', async () => {
    mockInvoke('charsearch_gemini_settings', async () => ({ keySaved: true, tier: 'free' }))
    mockInvoke('charsearch_gemini_check_key', async () => ({
      ok: false, code: 'bad-key', message: 'Google did not accept this key. Copy it again from Google AI Studio.',
    }))
    render(<CharSearchGeminiSettings />)
    const check = await screen.findByRole('button', { name: /Check key/ })
    await act(async () => {})
    await act(async () => {
      fireEvent.click(check)
    })
    expect(await screen.findByRole('status')).toHaveTextContent('Google did not accept this key.')
    expect(screen.queryByText(/Press Create API key/)).not.toBeInTheDocument()
  })

  it('saves the plan choice', async () => {
    const tiers: string[] = []
    mockInvoke('charsearch_gemini_settings', async () => ({ keySaved: true, tier: 'free' }))
    mockInvoke('charsearch_gemini_set_tier', async (args: { tier: string }) => {
      tiers.push(args.tier)
      return { keySaved: true, tier: args.tier }
    })
    render(<CharSearchGeminiSettings />)
    await act(async () => {})
    await act(async () => {
      fireEvent.click(screen.getByRole('radio', { name: 'Paid' }))
    })
    expect(tiers).toEqual(['paid'])
    expect(screen.getByRole('radio', { name: 'Paid' })).toHaveAttribute('aria-checked', 'true')
  })
})
