import type { Metadata } from "next";
import { LanesPage } from "../LanesPage";

export const metadata: Metadata = { title: "Spend by lane" };
export default function Page() { return <LanesPage />; }
