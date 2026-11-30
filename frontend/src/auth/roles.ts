import type { Role } from '../api/types'

// Which roles may do what, as the server enforces it (backend/app_api/http.py; docs/design/ui-rbac.md).
// The UI only decides what to offer: every one of these is refused again on the server.

/** Roles the server lets approve, report on, review and draft interventions, and read the Review Queue
 *  (`_guard(role=('csm', 'vpcsm'))`; admin always passes). */
export const WORKING_ROLES: Role[] = ['csm', 'vpcsm', 'admin']

/** Roles that may open ROI & Power-of-1 (`_finance_guard`) and the Journey Canvas. The canvas is a UI
 *  gate only: the server hands the account page's data to every role. */
export const EXECUTIVE_ROLES: Role[] = ['cfo', 'cro', 'admin']

export const ROLE_LABEL: Record<string, string> = { admin: 'Admin', cro: 'CRO', cfo: 'CFO', csm: 'CSM', vpcsm: 'VP CSM' }

export function roleLabel(role: string | null | undefined): string {
  return role ? (ROLE_LABEL[role] ?? role) : 'unknown'
}

/** "CFO, CRO and Admin" */
export function roleList(roles: readonly string[]): string {
  const labels = roles.map(roleLabel)
  return labels.length > 1 ? `${labels.slice(0, -1).join(', ')} and ${labels[labels.length - 1]}` : (labels[0] ?? '')
}
