import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { Markdown } from './Markdown'

describe('Markdown', () => {
  it('renders headings, emphasis and inline code', () => {
    const { container } = render(
      <Markdown text={'# Title\n\nSome **bold**, *italic* and `code` text.'} />,
    )

    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Title')
    const para = container.querySelector('p')
    expect(para).not.toBeNull()
    expect(para!.querySelector('strong')).toHaveTextContent('bold')
    expect(para!.querySelector('em')).toHaveTextContent('italic')
    expect(para!.querySelector('code')).toHaveTextContent('code')
  })

  it('renders bullet and ordered lists', () => {
    const { container } = render(<Markdown text={'- one\n- two\n\n1. first\n2. second'} />)

    // The renderer flushes the list on the blank line, so the bullets and the
    // numbers come out as two separate lists.
    const lists = container.querySelectorAll('ul')
    expect(lists).toHaveLength(2)
    expect(lists[0].querySelectorAll('li')).toHaveLength(2)
    expect(lists[1].querySelectorAll('li')).toHaveLength(2)
    expect(screen.getByText('one')).toBeInTheDocument()
    expect(screen.getByText('second')).toBeInTheDocument()
  })

  it('renders fenced code blocks verbatim', () => {
    const { container } = render(
      <Markdown text={'```js\nconst x = 1;\n```'} />,
    )

    const pre = container.querySelector('pre')
    expect(pre).not.toBeNull()
    expect(pre!.textContent).toContain('const x = 1;')
  })

  it('renders http links as anchors and escapes raw HTML', () => {
    const { container } = render(
      <Markdown text={'[clams](https://example.com) <script>alert(1)</script>'} />,
    )

    const link = screen.getByRole('link', { name: 'clams' })
    expect(link).toHaveAttribute('href', 'https://example.com')
    // Raw HTML must be escaped, never injected as a live <script> element.
    expect(container.querySelector('script')).toBeNull()
    expect(container.textContent).toContain('<script>alert(1)</script>')
  })
})
