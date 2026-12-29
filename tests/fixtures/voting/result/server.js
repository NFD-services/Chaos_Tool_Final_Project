var port = process.env.PORT || 4000;

var pool = new Pool({
  connectionString: 'postgres://postgres:postgres@db/postgres'
});

console.error("Waiting for db");
client.query('SELECT vote, COUNT(id) AS count FROM votes GROUP BY vote', [], cb);
