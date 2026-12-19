import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { Transcript } from './Transcript'
import type { ChatMessage } from './model'

function workLogDetails(): HTMLDetailsElement | null {
  return document.querySelector<HTMLDetailsElement>('details.chat-work-log')
}

function message(overrides: Partial<ChatMessage> & { id: string }): ChatMessage {
  return {
    session_id: 'session-1',
    role: 'assistant',
    message_kind: 'assistant',
    content: [{ type: 'text', text: 'answer' }],
    attachment_refs: [],
    delivery_refs: [],
    created_at: '2026-08-26T10:00:00Z',
    ...overrides,
  }
}

describe('Transcript', () => {
  it('is memoized so unrelated parent updates cannot re-render the list', () => {
    // React.memo wraps the component; the exotic $$typeof marker proves the
    // isolation is in place (composer typing / sidebar polling must not
    // re-parse every message).
    expect((Transcript as { $$typeof?: symbol }).$$typeof)
      .toBe(Symbol.for('react.memo'))
  })

  it('reuses the work-log details node when pending work becomes a saved tool result', () => {
    const human = message({
      id: 'human-1',
      message_kind: 'human',
      role: 'user',
      content: [{ type: 'text', text: 'question' }],
    })
    const { rerender } = render(
      <Transcript messages={[human]} running toolProgress={null} streamingChannel={null} />,
    )

    // While the agent works, the pending placeholder renders a work log.
    const pendingWork = workLogDetails()
    expect(pendingWork).not.toBeNull()
    pendingWork?.setAttribute('data-stamp', 'kept')

    // The first tool result is persisted. With position-stable segment keys
    // the same <details> node must be reused (no remount, no open-state reset,
    // no height jump while the user is scrolling).
    const toolResult = message({
      id: 'tool-1',
      message_kind: 'tool_result',
      role: 'user',
      content: [{ type: 'tool_result', tool_use_id: 'call-1', content: 'done' }],
    })
    rerender(
      <Transcript messages={[human, toolResult]} running toolProgress={null} streamingChannel={null} />,
    )

    const workLog = workLogDetails()
    expect(workLog).not.toBeNull()
    expect(workLog?.getAttribute('data-stamp')).toBe('kept')
    expect(screen.getByText('done')).toBeInTheDocument()
  })

  it('keeps message rows mounted when only streaming props change', () => {
    const human = message({
      id: 'human-1',
      message_kind: 'human',
      role: 'user',
      content: [{ type: 'text', text: 'question' }],
    })
    const assistant = message({ id: 'assistant-1' })
    const messages = [human, assistant]
    const { rerender } = render(
      <Transcript messages={messages} running={false} toolProgress={null} streamingChannel={null} />,
    )

    const row = screen.getByText('answer').closest('article')
    expect(row).not.toBeNull()
    row?.setAttribute('data-stamp', 'kept')

    // Unrelated streaming props change (a background turn reports progress):
    // memoized rows with unchanged message references must not remount.
    rerender(
      <Transcript
        messages={messages}
        running={false}
        toolProgress="Running: web_search"
        streamingChannel="text"
      />,
    )

    const sameRow = screen.getByText('answer').closest('article')
    expect(sameRow?.getAttribute('data-stamp')).toBe('kept')
    expect(screen.getByText('question')).toBeInTheDocument()
  })

  it('preserves an opened disclosure across unrelated re-renders', () => {
    const human = message({
      id: 'human-1',
      message_kind: 'human',
      role: 'user',
      content: [{ type: 'text', text: 'question' }],
    })
    const toolResult = message({
      id: 'tool-1',
      message_kind: 'tool_result',
      role: 'user',
      content: [{ type: 'tool_result', tool_use_id: 'call-1', content: 'done' }],
    })
    const { rerender } = render(
      <Transcript messages={[human, toolResult]} running={false} toolProgress={null} streamingChannel={null} />,
    )

    const workLog = workLogDetails()
    expect(workLog).not.toBeNull()
    // The user opens the work log; a re-render caused by unrelated props must
    // not reset the disclosure (which would collapse the height mid-scroll).
    if (workLog) workLog.open = true

    rerender(
      <Transcript
        messages={[human, toolResult]}
        running={false}
        toolProgress="Running: exec"
        streamingChannel={null}
      />,
    )

    expect(workLogDetails()?.open).toBe(true)
  })
})