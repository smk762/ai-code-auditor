// A whole-file unit: TypeScript isn't cut into functions.
export async function upload(url: string, file: Blob, token: string): Promise<Response> {
  return fetch(url, { method: "POST", body: file, headers: { Authorization: `Bearer ${token}` } });
}

export const redirectTo = (next: string) => {
  window.location.href = next;
};
