import type { Metadata } from "next";
import { ForecastPage } from "../ForecastPage";

export const metadata: Metadata = { title: "Spend forecast" };
export default function Page() { return <ForecastPage />; }
