import type { ReviewQueueItem } from './types'

function percent(score: number): string {
  return `${Math.round(score * 100)}%`
}

/** How the Review Queue shows QualitativeSignal.confidence, which is JSON and not always a number:
 *  - a plain score (0..1);
 *  - for a signal the model extracted, one score per subtype it read, plus `first` (the first one's score);
 *  - a marker in place of scores when extraction did not finish: {rate_limited: true} / {error: '…'}.
 *  A row is queued because some score was low, so the cell shows the lowest and the tooltip shows them all. */
export function confidenceView(confidence: ReviewQueueItem['confidence']): { text: string; title?: string } {
  if (typeof confidence === 'number') return Number.isFinite(confidence) ? { text: percent(confidence) } : { text: '—' }
  if (confidence && typeof confidence === 'object') {
    const scores = Object.entries(confidence).filter(
      (entry): entry is [string, number] => entry[0] !== 'first' && typeof entry[1] === 'number' && Number.isFinite(entry[1]),
    )
    if (scores.length > 0) {
      return {
        text: percent(Math.min(...scores.map(([, score]) => score))),
        title: scores.map(([subtype, score]) => `${subtype.replace(/_/g, ' ')} ${percent(score)}`).join(' · '),
      }
    }
    if (confidence.rate_limited === true) return { text: 'rate limited', title: 'The model was not asked: a rate limit was reached.' }
    if (typeof confidence.error === 'string') return { text: 'extraction failed', title: confidence.error }
  }
  return { text: '—' }
}
