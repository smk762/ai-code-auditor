import type { Metadata } from "next";
import { CostPage } from "./CostPage";

export const metadata: Metadata = { title: "Cost efficiency" };
export default function Page() { return <CostPage />; }
