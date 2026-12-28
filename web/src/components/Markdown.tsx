/** HTML the server rendered with render_markdown() (raw HTML escaped, unsafe links refused). The only place HTML is
 *  set, and the app has no markdown renderer of its own: pass it nothing else. */
export function Markdown({ html, className = "" }: { html: string; className?: string }) {
  // The exemption from the no-restricted-syntax ban is the config override for this file.
  return <div className={`prose ${className}`} dangerouslySetInnerHTML={{ __html: html }} />;
}
