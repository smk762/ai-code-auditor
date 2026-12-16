import type { Metadata } from "next";
import { WikiHomePage } from "./WikiHomePage";

export const metadata: Metadata = { title: "Wiki" };
export default function Page() { return <WikiHomePage />; }
