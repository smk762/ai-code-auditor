import type { Metadata } from "next";
import { ModelsPage } from "../ModelsPage";

export const metadata: Metadata = { title: "Spend by model" };
export default function Page() { return <ModelsPage />; }
