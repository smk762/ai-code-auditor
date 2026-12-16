"use client";
import Link from "next/link";
import type { AnchorHTMLAttributes } from "react";
import { isAppPage, safeUrl } from "@/lib/links";

type Props = AnchorHTMLAttributes<HTMLAnchorElement> & { href: string };

/** A link inside the site. Between the app's fixed pages it changes the page in place; to a detail page or anything
 *  the API serves it is an ordinary link. */
export function AppLink({ href, ...rest }: Props) {
  return isAppPage(href) ? <Link href={href} prefetch={false} {...rest} /> : <a href={href} {...rest} />;
}

/** A link whose address came from data. Anything but https shows as plain text, so a stored `javascript:` URL is
 *  never clickable. */
export function ExtLink({ href, children, ...rest }: Omit<Props, "href"> & { href: string | null | undefined }) {
  const url = safeUrl(href);
  return url ? <a href={url} target="_blank" rel="noopener noreferrer" {...rest}>{children}</a> : <>{children}</>;
}
