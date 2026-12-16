/** HTML the server rendered with render_markdown() (raw HTML escaped, unsafe links refused). The only place HTML is
 *  set, and the app has no markdown renderer of its own: pass it nothing else. */
export function Markdown({ html, className = "" }: { html: string; className?: string }) {
  // eslint-disable-next-line no-restricted-syntax -- the one place (see above)
  return <div className={`prose ${className}`} dangerouslySetInnerHTML={{ __html: html }} />;
}
