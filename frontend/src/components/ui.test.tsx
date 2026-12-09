import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { ErrorBoundary } from './ui'

function Exploding({ boom }: { boom: boolean }) {
  if (boom) throw new Error('panel exploded')
  return <p>panel is fine</p>
}

describe('ErrorBoundary', () => {
  it('renders children normally when nothing throws', () => {
    render(
      <ErrorBoundary>
        <Exploding boom={false} />
      </ErrorBoundary>,
    )

    expect(screen.getByText('panel is fine')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Retry view' })).not.toBeInTheDocument()
  })

  it('catches a render error, shows the message, and recovers on retry', () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    try {
      let boom = true
      const { rerender } = render(
        <ErrorBoundary label="Overview">
          <Exploding boom={boom} />
        </ErrorBoundary>,
      )

      expect(screen.getByText('Overview failed to render')).toBeInTheDocument()
      expect(screen.getByText('panel exploded')).toBeInTheDocument()

      // Once the underlying cause is gone (rerender with boom=false) the
      // boundary still shows the failure until "Retry view" clears it, then
      // the children render again.
      boom = false
      rerender(
        <ErrorBoundary label="Overview">
          <Exploding boom={boom} />
        </ErrorBoundary>,
      )
      expect(screen.getByRole('button', { name: 'Retry view' })).toBeInTheDocument()

      fireEvent.click(screen.getByRole('button', { name: 'Retry view' }))

      expect(screen.getByText('panel is fine')).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Retry view' })).not.toBeInTheDocument()
    } finally {
      consoleError.mockRestore()
    }
  })
})
