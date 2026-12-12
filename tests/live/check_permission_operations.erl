Password = os:getenv("RABBITMQ_DEFAULT_PASS"),
{ok, Params} = amqp_uri:parse("amqp://" ++ Username ++ ":" ++ Password ++ "@localhost/" ++ Vhost),
{ok, Connection} = amqp_connection:start(Params),
Check = fun({Operation, Exchange0, Queue0, Key0}) ->
    {ok, Channel} = amqp_connection:open_channel(Connection),
    Exchange = list_to_binary(Exchange0),
    Queue = list_to_binary(Queue0),
    Key = list_to_binary(Key0),
    try
        case Operation of
            "basic.publish" ->
                {'confirm.select_ok'} = amqp_channel:call(Channel, {'confirm.select', false}),
                ok = amqp_channel:register_confirm_handler(Channel, self()),
                Monitor = monitor(process, Channel),
                Properties = rabbit_framing_amqp_0_9_1:decode_properties(60, <<0:16>>),
                amqp_channel:cast(Channel, {'basic.publish', 0, Exchange, Key, false, false},
                                  {amqp_msg, Properties, <<"permission test">>}),
                Outcome = receive
                    {'basic.ack', _, _} -> accepted;
                    {'DOWN', Monitor, process, _, {shutdown, {server_initiated_close, 403, _}}} -> refused;
                    {'DOWN', Monitor, process, _, _} -> unexpected_close
                after 5000 -> timeout
                end,
                demonitor(Monitor, [flush]),
                Outcome;
            "basic.consume" ->
                {'basic.consume_ok', _} = amqp_channel:call(
                    Channel, {'basic.consume', 0, Queue, <<>>, false, true, false, false, []}),
                accepted;
            "queue.bind" ->
                {'queue.bind_ok'} = amqp_channel:call(Channel, {'queue.bind', 0, Queue, Exchange, Key, false, []}),
                accepted
        end
    catch
        exit:{{shutdown, {server_initiated_close, 403, _}}, _} -> refused
    after
        catch amqp_channel:close(Channel)
    end
end,
try
    Answers = lists:map(Check, Operations),
    io:format("operation-results ~s~n", [string:join([atom_to_list(A) || A <- Answers], " ")])
after
    catch amqp_connection:close(Connection)
end.
