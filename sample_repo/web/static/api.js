export function loadOrder(id) {
  return fetch('/api/orders/' + id).then((r) => r.json());
}
