export interface IntegrityWarnings {
  count: number;
  warnings: any[];
  dismissed: boolean;
}

/**
 * The banner's state after a `get_status` or `status_update`. The start-up check ends
 * before the backend listens, so the status is what carries its result. A status that does
 * not say (an older backend) keeps what is held, and so does one with the same warnings: a
 * dismissed banner does not come back with every status.
 */
export function integrityFromStatus(held: IntegrityWarnings | null, status: any): IntegrityWarnings | null {
  const warnings = status?.integrity_warnings;
  if (!Array.isArray(warnings)) return held;
  if (!warnings.length) return null;
  if (held && JSON.stringify(held.warnings) === JSON.stringify(warnings)) return held;
  return { count: warnings.length, warnings, dismissed: false };
}
