/**
 * Tests for Root component.
 * Root is a gating component that shows:
 *   1. ToolsGate until tools are ready
 *   2. Loading spinner until setup state is known
 *   3. SetupWizard if setup is not complete
 *   4. Repair gate if startup dependencies need repair
 *   5. App when everything is ready
 *
 * Depth from root: src/shell/ -> depth 2 -> ../../tests/setup/tauri
 */
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { mockInvoke } from '../../tests/setup/tauri'

// Heavy panels — mock them out so Root tests stay fast
vi.mock('./App', () => ({
  App: () => <div data-testid="app-panel">App</div>,
}))
vi.mock('../features/setup/ToolsGate', () => ({
  ToolsGate: ({ onReady }: { onReady: () => void }) => (
    <div data-testid="tools-gate">
      <button type="button" onClick={onReady}>
        Ready
      </button>
    </div>
  ),
}))
vi.mock('../SetupWizard', () => ({
  SetupWizard: ({ onComplete }: { onComplete: () => void }) => (
    <div data-testid="setup-wizard">
      <button type="button" onClick={onComplete}>
        Complete
      </button>
    </div>
  ),
}))

import { Root } from './Root'

function makeConfig(overrides: Record<string, unknown> = {}) {
  return JSON.stringify({
    type: 'config',
    setup_complete: true,
    setup_type: 'cpu',
    ...overrides,
  })
}

function makeSetupPlan(installs: string[][] = []) {
  return JSON.stringify({
    type: 'setup-plan',
    mode: 'cpu',
    rows: [],
    issues: [],
    installs,
    success_mode: 'cpu',
  })
}

describe('Root', () => {
  beforeEach(() => {
    mockInvoke('frontend_log', () => undefined)
    mockInvoke('discord_set_state', () => undefined)
  })

  it('shows ToolsGate first before tools are ready', () => {
    // tools_status never resolves — ToolsGate stays in checking phase
    // Our mock ToolsGate renders a "tools-gate" div
    mockInvoke('tools_status', () => new Promise(() => {}))
    render(<Root />)
    expect(screen.getByTestId('tools-gate')).toBeInTheDocument()
  })

  it('shows loading spinner after tools are ready while config loads', async () => {
    const user = userEvent.setup()
    // get_config never resolves — loading spinner persists
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => new Promise(() => {}))
    render(<Root />)

    // Simulate tools becoming ready
    await user.click(screen.getByRole('button', { name: 'Ready' }))

    await waitFor(() => {
      expect(screen.getByText('Loading settings...')).toBeInTheDocument()
    })
  })

  it('shows SetupWizard when setup_complete is false', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => makeConfig({ setup_complete: false }))
    render(<Root />)

    await user.click(screen.getByRole('button', { name: 'Ready' }))

    await waitFor(() => {
      expect(screen.getByTestId('setup-wizard')).toBeInTheDocument()
    })
  })

  it('shows checking dependencies spinner when setup is complete', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    // get_config resolves with setup complete; audio_setup_plan hangs
    mockInvoke('get_config', () => makeConfig())
    mockInvoke('audio_setup_plan', () => new Promise(() => {}))
    render(<Root />)

    await user.click(screen.getByRole('button', { name: 'Ready' }))

    await waitFor(() => {
      expect(screen.getByText(/Checking.*Engine/i)).toBeInTheDocument()
    })
  })

  it('shows App when all dependencies are satisfied', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => makeConfig())
    mockInvoke('audio_setup_plan', () => makeSetupPlan([]))
    render(<Root />)

    await user.click(screen.getByRole('button', { name: 'Ready' }))

    await waitFor(() => {
      expect(screen.getByTestId('app-panel')).toBeInTheDocument()
    })
  })

  it('shows repair gate when dependencies need install', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => makeConfig())
    mockInvoke('audio_setup_plan', () =>
      makeSetupPlan([['pip', 'install', 'torch']]),
    )
    render(<Root />)

    await user.click(screen.getByRole('button', { name: 'Ready' }))

    await waitFor(() => {
      expect(screen.getByText(/CPU AI Engine Needs Setup/i)).toBeInTheDocument()
    })
  })

  it('shows GPU Engine label when setup_type is gpu', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => makeConfig({ setup_type: 'gpu' }))
    mockInvoke('audio_setup_plan', () =>
      makeSetupPlan([['pip', 'install', 'torch']]),
    )
    render(<Root />)

    await user.click(screen.getByRole('button', { name: 'Ready' }))

    await waitFor(() => {
      expect(screen.getByText(/GPU AI Engine Needs Setup/i)).toBeInTheDocument()
    })
  })

  // The engine check's own words (backend/amv_audio/setup.py) on a computer
  // with nothing installed yet, and the install steps it plans.
  const GPU_TORCH = ['-m', 'pip', 'install', '--upgrade', 'torch==2.11.0+cu128', 'torchvision==0.26.0+cu128']
  const GPU_STACK = ['-m', 'pip', 'install', '--upgrade', 'typing_extensions', 'audio-separator[gpu]', 'numpy==2.4.4']
  function freshGpuPlan() {
    return JSON.stringify({
      type: 'setup-plan',
      mode: 'gpu',
      rows: [
        { component: 'Detected GPU', status: 'NVIDIA GeForce RTX 4070' },
        { component: 'Current Mode', status: 'NOT INSTALLED' },
        { component: 'PyTorch', status: 'Missing' },
      ],
      issues: ['Install PyTorch with CUDA 12.8', 'Install audio-separator[gpu], typing_extensions, and pydub', 'Repair the NumPy/Numba audio runtime'],
      installs: [GPU_TORCH, GPU_STACK],
      success_mode: null,
    })
  }

  it('calls a brand-new install first-time setup, with its download size, not a repair', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => makeConfig({ setup_type: 'gpu' }))
    mockInvoke('audio_setup_plan', freshGpuPlan)
    mockInvoke('audio_setup', () => new Promise(() => {}))
    render(<Root />)
    await user.click(screen.getByRole('button', { name: 'Ready' }))

    expect(await screen.findByRole('heading', { name: 'Set Up GPU AI Engine' })).toBeInTheDocument()
    expect(screen.getByText(/^First-time setup:/)).toBeInTheDocument()
    expect(screen.getByText('About 3.3 GB to download.')).toBeInTheDocument()
    expect(screen.getByText(/This takes a while/)).toBeInTheDocument()
    expect(screen.getByText('Install the NumPy/Numba audio runtime')).toBeInTheDocument()
    expect(screen.queryByText(/Repair/)).toBeNull()

    await user.click(screen.getByRole('button', { name: 'Install GPU AI Engine' }))
    expect(await screen.findByRole('heading', { name: 'Installing GPU AI Engine' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Installing' })).toBeDisabled()
    expect(screen.queryByText(/Repairing/)).toBeNull()
  })

  it('keeps the repair wording, with an "up to" size, when the engine is installed but broken', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => makeConfig({ setup_type: 'gpu' }))
    mockInvoke('audio_setup_plan', () => JSON.stringify({
      type: 'setup-plan',
      mode: 'gpu',
      rows: [{ component: 'Current Mode', status: 'GPU' }],
      issues: ['Install audio-separator[gpu], typing_extensions, and pydub'],
      installs: [GPU_STACK],
      success_mode: null,
    }))
    mockInvoke('audio_setup', () => new Promise(() => {}))
    render(<Root />)
    await user.click(screen.getByRole('button', { name: 'Ready' }))

    expect(await screen.findByRole('heading', { name: 'GPU AI Engine Needs Setup' })).toBeInTheDocument()
    expect(screen.getByText(/^Up to about 500 MB to download, usually much less/)).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Repair GPU AI Engine' }))
    expect(await screen.findByRole('heading', { name: 'Repairing GPU AI Engine' })).toBeInTheDocument()
  })

  it('"Continue Anyway" button on repair gate advances to App', async () => {
    const user = userEvent.setup()
    mockInvoke('tools_status', () => new Promise(() => {}))
    mockInvoke('get_config', () => makeConfig())
    mockInvoke('audio_setup_plan', () =>
      makeSetupPlan([['pip', 'install', 'torch']]),
    )
    render(<Root />)

    await user.click(screen.getByRole('button', { name: 'Ready' }))
    await waitFor(() => screen.getByText(/CPU AI Engine Needs Setup/i))

    await user.click(screen.getByRole('button', { name: /skip for now/i }))

    await waitFor(() => {
      expect(screen.getByTestId('app-panel')).toBeInTheDocument()
    })
  })
})
