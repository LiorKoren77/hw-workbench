/** Why the server refused a request, in its own words: the `detail` of its answer is a text, or a
 * list with an entry for each wrong value. Null if there is none (a proxy's error page). */
export async function reasonOf(res: Response): Promise<string | null> {
  const detail: unknown = await res.json().then((body) => body?.detail, () => null);
  if (typeof detail === "string") return detail || null;
  if (!Array.isArray(detail)) return null;
  const reasons = detail.map(({ loc, msg }: { loc?: unknown[]; msg?: string }) =>
    // No place: what is wrong is how the values go together.
    loc?.length ? `${loc.join(".")}: ${msg}` : msg,
  );
  return reasons.join("; ") || null;
}
