import type { Metadata, Viewport } from "next";
import type { ReactNode } from "react";
import { Shell } from "@/components/Shell";
import { BOOT } from "@/lib/prefs";
import "./globals.css";

export const metadata: Metadata = { title: { default: "ai-code-auditor", template: "%s · ai-code-auditor" } };
export const viewport: Viewport = { width: "device-width", initialScale: 1 };

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning>
      <head>
        {/* eslint-disable-next-line no-restricted-syntax -- a constant script, hashed into the page's CSP */}
        <script dangerouslySetInnerHTML={{ __html: BOOT }} />
      </head>
      <body><Shell>{children}</Shell></body>
    </html>
  );
}
