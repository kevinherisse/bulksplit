"""Porte entre le réseau fermé de l'application et l'extérieur : les visites entrent, les e-mails sortent, rien d'autre.

Tourne dans son propre conteneur, sans données ni mot de passe. PORTE="8000=bulksplit:8000 465=smtp.exemple.fr:465"
"""
import asyncio
import os

IDLE, MOST = 130, 300            # secondes sans échange avant de fermer ; connexions en même temps
_open = 0


async def pump(source: asyncio.StreamReader, to: asyncio.StreamWriter, last: list[float]) -> None:
    """`last` : dernier échange, dans un sens ou dans l'autre (un long envoi de photos n'est pas une connexion oubliée)."""
    clock = asyncio.get_running_loop().time
    while True:
        try:
            data = await asyncio.wait_for(source.read(65536), IDLE)
        except TimeoutError:
            if clock() - last[0] < IDLE:
                continue
            raise
        if not data:
            break
        last[0] = clock()
        to.write(data)
        await to.drain()
    if to.can_write_eof():
        to.write_eof()


def gate(host: str, port: int):
    async def carry(reader, writer):
        global _open
        ends = [writer]
        _open += 1
        try:
            if _open > MOST:
                return
            there, back = await asyncio.wait_for(asyncio.open_connection(host, port), 10)
            ends.append(back)
            last = [asyncio.get_running_loop().time()]
            async with asyncio.TaskGroup() as both:
                both.create_task(pump(reader, back, last))
                both.create_task(pump(there, writer, last))
        except* (OSError, TimeoutError):
            pass                 # coupé d'un côté : on ferme l'autre
        finally:
            _open -= 1
            for w in ends:
                w.close()
    return carry


def read(rules: str) -> list[tuple[int, str, int]]:
    out = []
    for rule in rules.split():
        here, _, there = rule.partition("=")
        host, _, port = there.rpartition(":")
        out.append((int(here), host, int(port)))
    return out


async def main() -> None:
    servers = [await asyncio.start_server(gate(host, port), "0.0.0.0", here) for here, host, port in read(os.environ["PORTE"])]
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    asyncio.run(main())
