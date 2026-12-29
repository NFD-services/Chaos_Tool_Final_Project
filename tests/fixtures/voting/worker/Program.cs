namespace Worker
{
    public class Program
    {
        public static int Main(string[] args)
        {
            var pgsql = OpenDbConnection("Server=db;Username=postgres;Password=postgres;");
            var redisConn = OpenRedisConnection("redis");
            Console.Error.WriteLine("Waiting for db");
            command.CommandText = "INSERT INTO votes (id, vote) VALUES (@id, @vote)";
            return 0;
        }
    }
}
