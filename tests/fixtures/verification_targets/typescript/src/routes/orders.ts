export function badgeColour(props: { status: string }): string {
  let colour = "grey";
  switch (props.status) {
    case "ok":
      colour = "green";
      break;
    default:
      colour = "red";
  }
  return colour;
}
