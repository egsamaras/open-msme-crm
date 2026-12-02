/** Who may ask for a KYB flag to be cleared: the account's RM, compliance, admin. Cosmetic: the
 * server enforces it. */
export function canAskToClear(role: string | undefined, userId: string | undefined, account: { rm_id: string | null }): boolean {
  if (role === 'COMPLIANCE' || role === 'ADMIN') return true
  return role === 'RM' && account.rm_id === userId
}
