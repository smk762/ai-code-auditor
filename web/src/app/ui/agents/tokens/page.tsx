import type { Metadata } from "next";
import { TokensPage } from "./TokensPage";

export const metadata: Metadata = { title: "Agent tokens" };
export default function Page() { return <TokensPage />; }
