// Reads that depend on tables which are created on first use.
//
// A read used to carry its CREATE TABLE IF NOT EXISTS statements on every call. Turso treats
// those as writes, and the database has one writer at a time: whenever a job held the write
// lock, loading the Replies tab waited behind it until the request timed out. Now the read
// goes out alone, and the tables are created only if one turns out to be missing.
export async function readWithSchema(env, run, schemas, statements) {
  try {
    return await run(env, statements);
  } catch (error) {
    if (!/no such table/i.test(String(error?.message || error))) throw error;
    await run(env, schemas.map(schema => [schema]));
    return run(env, statements);
  }
}
