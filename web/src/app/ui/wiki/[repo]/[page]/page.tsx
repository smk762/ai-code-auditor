import type { Metadata } from "next";
import { WikiPage } from "../../WikiPage";

export const metadata: Metadata = { title: "Wiki" };
export const dynamicParams = false;
// One placeholder, served for every id (routes.mjs); the page reads the id from the address bar.
export const generateStaticParams = () => [{ repo: "_", page: "_" }];
export default function Page() { return <WikiPage />; }
